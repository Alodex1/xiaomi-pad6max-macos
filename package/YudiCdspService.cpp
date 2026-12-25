// SPDX-License-Identifier: BSD-2-Clause-Patent
// Xiaomi Pad 6 Max 14 (yudi, SM8475) Hexagon v69 CDSP NPU IOKit service & user client.
//
// Publishes IOService "YudiCdspNpu" with IOUserClient "YudiCdspNpuUserClient" so userspace
// runtimes (libcdsprpc_macos.dylib, yudi-npu-cli, llama.cpp ggml-hexagon, CoreML custom layers)
// can allocate zero-copy Stage-1 SMMU tensor buffers (clientMemoryForType) and invoke FastRPC
// methods on Hexagon v69 CDSP with SIP & AMFI 100% intact.

#include <IOKit/IOBufferMemoryDescriptor.h>
#include <IOKit/IOLib.h>
#include <IOKit/IOPlatformExpert.h>
#include <IOKit/IOService.h>
#include <IOKit/IOUserClient.h>
#include <libkern/c++/OSMetaClass.h>
#include <mach/kmod.h>
#include <string.h>
#include "YudiCdspAbi.h"

extern kmod_info_t g_kernel_kmod_info;
extern "C" void yudi_cdsp_service_static_init(void) __asm__("__GLOBAL__sub_I_YudiCdspService.cpp");

extern "C" {
int yudi_cdsp_launch(void);
int yudi_cdsp_ping(uint32_t *out_us, uint32_t *out_handle, int32_t *out_rv);
int yudi_cdsp_alloc_tensor(uint32_t reqBytes, uint32_t *outSlot, uint64_t *outFullIova, uint32_t *outAlignedBytes);
int yudi_cdsp_free_tensor(uint32_t slot);
IOBufferMemoryDescriptor *yudi_cdsp_tensor_memory(uint32_t slot);
int yudi_cdsp_rpc_open(const char *uri, uint32_t *out_handle, int32_t *out_dlerr, uint32_t *out_us);
int yudi_cdsp_rpc_invoke(uint32_t handle, uint32_t mid,
                         const void *in_buf, uint32_t in_len, uint64_t ext_in_iova,
                         void *out_buf, uint32_t out_len, uint64_t ext_out_iova,
                         int32_t *out_rv, uint32_t *out_us);
void yudi_cdsp_fill_info(YudiCdspInfo *info);
extern volatile int32_t native_cdsp_stats[16];
}

class YudiCdspNpu : public IOService {
    OSDeclareDefaultStructors(YudiCdspNpu)
public:
    bool startNpu() {
        setName(YUDI_CDSP_SERVICE_NAME);
        setProperty("model", "Qualcomm Hexagon v69 CDSP (HTP + 4x128B HVX)");
        setProperty("hexagon-arch", (unsigned long long)YUDI_CDSP_ARCH_HEXAGON, 32);
        setProperty("hvx-threads", (unsigned long long)YUDI_CDSP_HVX_THREADS, 32);
        setProperty("hvx-vector-bytes", (unsigned long long)YUDI_CDSP_HVX_VEC_BYTES, 32);
        setProperty("NativeSandboxGrantProcess", "*");
        setProperty("IOUserClientClass", YUDI_CDSP_USERCLIENT_NAME);
        registerService();
        return true;
    }
};
OSDefineMetaClassAndStructors(YudiCdspNpu, IOService)

class YudiCdspNpuUserClient : public IOUserClient {
    OSDeclareDefaultStructors(YudiCdspNpuUserClient)
    YudiCdspNpu *npu = nullptr;
    uint32_t ownedMask = 0;
public:
    bool initWithTask(task_t task, void *security, UInt32 type, OSDictionary *properties) override {
        return IOUserClient::initWithTask(task, security, type, properties);
    }

    bool start(IOService *provider) override {
        npu = OSDynamicCast(YudiCdspNpu, provider);
        if (!npu || !IOUserClient::start(provider)) {
            npu = nullptr;
            return false;
        }
        return true;
    }

    IOReturn clientClose() override {
        for (uint32_t s = 0; s < YUDI_CDSP_MAX_TENSORS; ++s) {
            if (ownedMask & (1u << s)) {
                (void)yudi_cdsp_free_tensor(s);
            }
        }
        ownedMask = 0;
        terminate();
        return kIOReturnSuccess;
    }

    IOReturn clientMemoryForType(UInt32 type, IOOptionBits *options, IOMemoryDescriptor **memory) override {
        if (!options || !memory || type >= YUDI_CDSP_MAX_TENSORS) return kIOReturnBadArgument;
        IOBufferMemoryDescriptor *m = yudi_cdsp_tensor_memory(type);
        if (!m) return kIOReturnNotFound;
        *options = 0;
        *memory = m; /* caller consumes retained reference */
        return kIOReturnSuccess;
    }

    IOReturn externalMethod(uint32_t selector, IOExternalMethodArguments *args,
                            IOExternalMethodDispatch *, OSObject *, void *) override {
        if (!args || !npu) return kIOReturnBadArgument;

        switch (selector) {
        case kYudiCdspCmdGetInfo: {
            if (!args->structureOutput || args->structureOutputSize < sizeof(YudiCdspInfo))
                return kIOReturnBadArgument;
            YudiCdspInfo info = {};
            yudi_cdsp_fill_info(&info);
            memcpy(args->structureOutput, &info, sizeof(info));
            args->structureOutputSize = sizeof(info);
            return kIOReturnSuccess;
        }
        case kYudiCdspCmdStart: {
            const int rc = yudi_cdsp_launch();
            if (args->scalarOutput && args->scalarOutputCount >= 1) {
                args->scalarOutput[0] = (uint64_t)(int64_t)native_cdsp_stats[0];
            }
            return rc == 0 ? kIOReturnSuccess : kIOReturnNotReady;
        }
        case kYudiCdspCmdPing: {
            if (!args->scalarOutput || args->scalarOutputCount < 3) return kIOReturnBadArgument;
            uint32_t us = 0, handle = 0;
            int32_t rv = 0;
            const int rc = yudi_cdsp_ping(&us, &handle, &rv);
            args->scalarOutput[0] = us;
            args->scalarOutput[1] = handle;
            args->scalarOutput[2] = (uint64_t)(int64_t)rv;
            return rc == 0 ? kIOReturnSuccess : kIOReturnError;
        }
        case kYudiCdspCmdAllocTensor: {
            if (args->scalarInputCount < 1 || !args->scalarOutput || args->scalarOutputCount < 3)
                return kIOReturnBadArgument;
            uint32_t slot = 0, aligned = 0;
            uint64_t iova = 0;
            const int rc = yudi_cdsp_alloc_tensor((uint32_t)args->scalarInput[0], &slot, &iova, &aligned);
            if (rc != 0) return kIOReturnNoMemory;
            if (slot < 32u) ownedMask |= (1u << slot);
            args->scalarOutput[0] = slot;
            args->scalarOutput[1] = iova;
            args->scalarOutput[2] = aligned;
            return kIOReturnSuccess;
        }
        case kYudiCdspCmdFreeTensor: {
            if (args->scalarInputCount < 1) return kIOReturnBadArgument;
            const uint32_t slot = (uint32_t)args->scalarInput[0];
            if (slot >= YUDI_CDSP_MAX_TENSORS || !(ownedMask & (1u << slot))) return kIOReturnNotPermitted;
            ownedMask &= ~(1u << slot);
            return yudi_cdsp_free_tensor(slot) == 0 ? kIOReturnSuccess : kIOReturnNotFound;
        }
        case kYudiCdspCmdOpenHandle: {
            if (!args->structureInput || args->structureInputSize < sizeof(YudiCdspOpenReq) ||
                !args->structureOutput || args->structureOutputSize < sizeof(YudiCdspOpenResp))
                return kIOReturnBadArgument;
            YudiCdspOpenReq req = {};
            memcpy(&req, args->structureInput, sizeof(req));
            req.uri[sizeof(req.uri) - 1] = 0;
            YudiCdspOpenResp resp = {};
            resp.retval = yudi_cdsp_rpc_open(req.uri, &resp.handle, &resp.dlerr, &resp.latency_us);
            memcpy(args->structureOutput, &resp, sizeof(resp));
            args->structureOutputSize = sizeof(resp);
            return kIOReturnSuccess;
        }
        case kYudiCdspCmdInvoke: {
            if (!args->structureInput || args->structureInputSize < sizeof(YudiCdspInvokeReq) ||
                !args->structureOutput || args->structureOutputSize < sizeof(YudiCdspInvokeResp))
                return kIOReturnBadArgument;
            const YudiCdspInvokeReq *req = static_cast<const YudiCdspInvokeReq *>(args->structureInput);
            auto *resp = static_cast<YudiCdspInvokeResp *>(args->structureOutput);
            bzero(resp, sizeof(*resp));
            int32_t rv = -1;
            uint32_t us = 0;
            const int rc = yudi_cdsp_rpc_invoke(
                req->handle, req->method_id,
                req->inline_in, req->in_len, req->ext_in_iova,
                resp->inline_out, req->out_len, req->ext_out_iova,
                &rv, &us);
            resp->retval = (rc == 0) ? rv : rc;
            resp->latency_us = us;
            resp->out_len = (rc == 0 && !req->ext_out_iova) ? req->out_len : 0u;
            args->structureOutputSize = sizeof(*resp);
            return rc == 0 ? kIOReturnSuccess : kIOReturnError;
        }
        default:
            return kIOReturnUnsupported;
        }
    }
};
OSDefineMetaClassAndStructors(YudiCdspNpuUserClient, IOUserClient)

static uint32_t gCdspSvcRegistered = 0;

extern "C" void yudi_cdsp_service_start(void) {
    uint32_t expected = 0;
    if (!__atomic_compare_exchange_n(&gCdspSvcRegistered, &expected, 1u, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
        return;

    void *handle = OSMetaClass::preModLoad(g_kernel_kmod_info.name);
    if (!handle) return;
    yudi_cdsp_service_static_init();
    if (OSMetaClass::postModLoad(handle) != 0) return;

    IOService *platform = IOService::getPlatform();
    YudiCdspNpu *npu = OSTypeAlloc(YudiCdspNpu);
    if (!platform || !npu || !npu->init() || !npu->attach(platform)) {
        if (npu) npu->release();
        return;
    }
    if (!npu->start(platform) || !npu->startNpu()) {
        npu->detach(platform);
        npu->release();
        return;
    }
    IOLog("[YUDI-CDSP] published IOService '%s' (Hexagon v69 NPU UserClient ready)\n", YUDI_CDSP_SERVICE_NAME);
    npu->release();
}
