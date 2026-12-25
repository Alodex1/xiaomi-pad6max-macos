/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Clean-room macOS userspace FastRPC / Hexagon v69 CDSP NPU client library. */

#include "libcdsprpc_macos.h"
#include <IOKit/IOKitLib.h>
#include <mach/mach.h>
#include <pthread.h>
#include <string.h>

typedef struct {
    int       used;
    uint32_t  slot;
    uint64_t  iova;
    mach_vm_address_t addr;
    mach_vm_size_t    size;
} MappedTensor;

static pthread_mutex_t gLock = PTHREAD_MUTEX_INITIALIZER;
static io_connect_t    gConn = IO_OBJECT_NULL;
static MappedTensor    gMap[YUDI_CDSP_MAX_TENSORS];

static io_connect_t ensureConnectLocked(void)
{
    if (gConn != IO_OBJECT_NULL) return gConn;
    io_service_t svc = IOServiceGetMatchingService(kIOMainPortDefault,
                                                   IOServiceMatching(YUDI_CDSP_SERVICE_NAME));
    if (svc == IO_OBJECT_NULL) return IO_OBJECT_NULL;
    io_connect_t conn = IO_OBJECT_NULL;
    kern_return_t kr = IOServiceOpen(svc, mach_task_self(), 0, &conn);
    IOObjectRelease(svc);
    if (kr != KERN_SUCCESS) return IO_OBJECT_NULL;
    gConn = conn;
    return gConn;
}

int yudi_npu_get_info(YudiCdspInfo *out_info)
{
    if (!out_info) return -22;
    pthread_mutex_lock(&gLock);
    io_connect_t conn = ensureConnectLocked();
    if (conn == IO_OBJECT_NULL) { pthread_mutex_unlock(&gLock); return -19; }
    size_t outSz = sizeof(*out_info);
    kern_return_t kr = IOConnectCallStructMethod(conn, kYudiCdspCmdGetInfo,
                                                 NULL, 0, out_info, &outSz);
    pthread_mutex_unlock(&gLock);
    return kr == KERN_SUCCESS ? 0 : -5;
}

int yudi_npu_start(int32_t *out_stage)
{
    pthread_mutex_lock(&gLock);
    io_connect_t conn = ensureConnectLocked();
    if (conn == IO_OBJECT_NULL) { pthread_mutex_unlock(&gLock); return -19; }
    uint64_t out[1] = {0};
    uint32_t outCnt = 1;
    kern_return_t kr = IOConnectCallScalarMethod(conn, kYudiCdspCmdStart,
                                                 NULL, 0, out, &outCnt);
    pthread_mutex_unlock(&gLock);
    if (out_stage) *out_stage = (int32_t)out[0];
    return kr == KERN_SUCCESS ? 0 : -5;
}

int yudi_npu_ping(uint32_t *out_latency_us, uint32_t *out_handle, int32_t *out_rv)
{
    pthread_mutex_lock(&gLock);
    io_connect_t conn = ensureConnectLocked();
    if (conn == IO_OBJECT_NULL) { pthread_mutex_unlock(&gLock); return -19; }
    uint64_t out[3] = {0, 0, 0};
    uint32_t outCnt = 3;
    kern_return_t kr = IOConnectCallScalarMethod(conn, kYudiCdspCmdPing,
                                                 NULL, 0, out, &outCnt);
    pthread_mutex_unlock(&gLock);
    if (out_latency_us) *out_latency_us = (uint32_t)out[0];
    if (out_handle)     *out_handle     = (uint32_t)out[1];
    if (out_rv)         *out_rv         = (int32_t)out[2];
    return kr == KERN_SUCCESS ? 0 : -5;
}

void *rpcmem_alloc_macos(size_t bytes, uint32_t *out_slot, uint64_t *out_full_iova, size_t *out_aligned_bytes)
{
    if (!bytes) return NULL;
    pthread_mutex_lock(&gLock);
    io_connect_t conn = ensureConnectLocked();
    if (conn == IO_OBJECT_NULL) { pthread_mutex_unlock(&gLock); return NULL; }

    uint64_t in[1] = { (uint64_t)bytes };
    uint64_t out[3] = { 0, 0, 0 };
    uint32_t outCnt = 3;
    kern_return_t kr = IOConnectCallScalarMethod(conn, kYudiCdspCmdAllocTensor,
                                                 in, 1, out, &outCnt);
    if (kr != KERN_SUCCESS) { pthread_mutex_unlock(&gLock); return NULL; }

    uint32_t slot = (uint32_t)out[0];
    mach_vm_address_t addr = 0;
    mach_vm_size_t sz = 0;
    kr = IOConnectMapMemory64(conn, slot, mach_task_self(), &addr, &sz, kIOMapAnywhere);
    if (kr != KERN_SUCCESS || !addr) {
        uint64_t fin[1] = { slot };
        uint32_t fcnt = 0;
        (void)IOConnectCallScalarMethod(conn, kYudiCdspCmdFreeTensor, fin, 1, NULL, &fcnt);
        pthread_mutex_unlock(&gLock);
        return NULL;
    }

    if (slot < YUDI_CDSP_MAX_TENSORS) {
        gMap[slot].used = 1;
        gMap[slot].slot = slot;
        gMap[slot].iova = out[1];
        gMap[slot].addr = addr;
        gMap[slot].size = sz;
    }
    pthread_mutex_unlock(&gLock);

    if (out_slot)          *out_slot          = slot;
    if (out_full_iova)     *out_full_iova     = out[1];
    if (out_aligned_bytes) *out_aligned_bytes = (size_t)out[2];
    return (void *)(uintptr_t)addr;
}

uint64_t rpcmem_to_iova_macos(const void *va)
{
    if (!va) return 0;
    const mach_vm_address_t target = (mach_vm_address_t)(uintptr_t)va;
    uint64_t found = 0;
    pthread_mutex_lock(&gLock);
    for (unsigned i = 0; i < YUDI_CDSP_MAX_TENSORS; ++i) {
        if (gMap[i].used && target >= gMap[i].addr && target < gMap[i].addr + gMap[i].size) {
            found = gMap[i].iova + (target - gMap[i].addr);
            break;
        }
    }
    pthread_mutex_unlock(&gLock);
    return found;
}

void rpcmem_free_macos(void *va)
{
    if (!va) return;
    const mach_vm_address_t target = (mach_vm_address_t)(uintptr_t)va;
    pthread_mutex_lock(&gLock);
    for (unsigned i = 0; i < YUDI_CDSP_MAX_TENSORS; ++i) {
        if (gMap[i].used && gMap[i].addr == target) {
            if (gConn != IO_OBJECT_NULL) {
                (void)IOConnectUnmapMemory64(gConn, gMap[i].slot, mach_task_self(), gMap[i].addr);
                uint64_t fin[1] = { gMap[i].slot };
                uint32_t fcnt = 0;
                (void)IOConnectCallScalarMethod(gConn, kYudiCdspCmdFreeTensor, fin, 1, NULL, &fcnt);
            }
            memset(&gMap[i], 0, sizeof(gMap[i]));
            break;
        }
    }
    pthread_mutex_unlock(&gLock);
}

int remote_handle64_open_macos(const char *uri, remote_handle64 *out_h, uint32_t *out_us)
{
    if (!uri || !out_h) return -22;
    pthread_mutex_lock(&gLock);
    io_connect_t conn = ensureConnectLocked();
    if (conn == IO_OBJECT_NULL) { pthread_mutex_unlock(&gLock); return -19; }
    YudiCdspOpenReq req;
    memset(&req, 0, sizeof(req));
    strncpy(req.uri, uri, sizeof(req.uri) - 1);
    YudiCdspOpenResp resp;
    memset(&resp, 0, sizeof(resp));
    size_t outSz = sizeof(resp);
    kern_return_t kr = IOConnectCallStructMethod(conn, kYudiCdspCmdOpenHandle,
                                                 &req, sizeof(req), &resp, &outSz);
    pthread_mutex_unlock(&gLock);
    if (kr != KERN_SUCCESS) return -5;
    *out_h = (remote_handle64)resp.handle;
    if (out_us) *out_us = resp.latency_us;
    return resp.retval != 0 ? resp.retval : resp.dlerr;
}

int remote_handle64_invoke_macos(remote_handle64 h, uint32_t method_id,
                                 const void *in_buf, uint32_t in_len,
                                 void *out_buf, uint32_t out_len,
                                 int32_t *out_dsp_rv, uint32_t *out_us)
{
    YudiCdspInvokeReq req;
    memset(&req, 0, sizeof(req));
    req.handle    = (uint32_t)h;
    req.method_id = method_id;
    req.in_len    = in_len;
    req.out_len   = out_len;

    if (in_buf && in_len) {
        uint64_t iova = rpcmem_to_iova_macos(in_buf);
        if (iova) req.ext_in_iova = iova;
        else if (in_len <= YUDI_CDSP_INLINE_MAX) memcpy(req.inline_in, in_buf, in_len);
        else return -22;
    }
    if (out_buf && out_len) {
        uint64_t iova = rpcmem_to_iova_macos(out_buf);
        if (iova) req.ext_out_iova = iova;
        else if (out_len > YUDI_CDSP_INLINE_MAX) return -22;
    }

    pthread_mutex_lock(&gLock);
    io_connect_t conn = ensureConnectLocked();
    if (conn == IO_OBJECT_NULL) { pthread_mutex_unlock(&gLock); return -19; }
    YudiCdspInvokeResp resp;
    memset(&resp, 0, sizeof(resp));
    size_t outSz = sizeof(resp);
    kern_return_t kr = IOConnectCallStructMethod(conn, kYudiCdspCmdInvoke,
                                                 &req, sizeof(req), &resp, &outSz);
    pthread_mutex_unlock(&gLock);
    if (kr != KERN_SUCCESS) return -5;
    if (out_buf && out_len && !req.ext_out_iova) {
        memcpy(out_buf, resp.inline_out, out_len);
    }
    if (out_dsp_rv) *out_dsp_rv = resp.retval;
    if (out_us)     *out_us     = resp.latency_us;
    return 0;
}
