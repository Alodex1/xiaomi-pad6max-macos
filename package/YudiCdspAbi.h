/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Shared kernel <-> userspace ABI for Xiaomi Pad 6 Max 14 (yudi, SM8475)
 * Hexagon v69 CDSP NPU service (IOService "YudiCdspNpu" / "YudiCdspNpuUserClient"). */
#ifndef YUDI_CDSP_ABI_H
#define YUDI_CDSP_ABI_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define YUDI_CDSP_SERVICE_NAME     "YudiCdspNpu"
#define YUDI_CDSP_USERCLIENT_NAME  "YudiCdspNpuUserClient"
#define YUDI_CDSP_ABI_VERSION      1u

/* SM8475 Hexagon v69 CDSP hardware constants */
#define YUDI_CDSP_PAS_ID           18u
#define YUDI_CDSP_ARCH_HEXAGON     0x69u      /* Hexagon v69 (HTP + 4x 128B HVX) */
#define YUDI_CDSP_HVX_THREADS      4u
#define YUDI_CDSP_HVX_VEC_BYTES    128u
#define YUDI_CDSP_MAX_TENSORS      32u
#define YUDI_CDSP_TENSOR_IOVA_BASE 0x80000000u
#define YUDI_CDSP_TENSOR_APERTURE  0x04000000u /* 64 MiB Stage-1 compute_cb2 aperture */

enum YudiCdspSelector {
    kYudiCdspCmdGetInfo     = 0, /* structOut: YudiCdspInfo */
    kYudiCdspCmdStart       = 1, /* scalarOut[0]: stage */
    kYudiCdspCmdPing        = 2, /* scalarOut[0]: latency_us, [1]: handle, [2]: retval */
    kYudiCdspCmdAllocTensor = 3, /* scalarIn[0]: bytes -> scalarOut[0]: slot_id, [1]: full_iova, [2]: aligned_bytes */
    kYudiCdspCmdFreeTensor  = 4, /* scalarIn[0]: slot_id */
    kYudiCdspCmdOpenHandle  = 5, /* structIn: YudiCdspOpenReq -> structOut: YudiCdspOpenResp */
    kYudiCdspCmdInvoke      = 6, /* structIn: YudiCdspInvokeReq -> structOut: YudiCdspInvokeResp */
};

typedef struct {
    uint32_t abi_version;
    uint32_t arch_version;     /* 0x69 (Hexagon v69) */
    int32_t  dsp_stage;        /* native_cdsp_stats[0] (>=8 ready, >=9 fastrpc attached) */
    int32_t  last_error;       /* native_cdsp_stats[1] */
    uint32_t slave_bits;       /* smp2p-cdsp item 94 slave-kernel bits */
    uint32_t fw_kb;            /* loaded cdsp.mdt total KiB */
    uint32_t ready_ms;         /* PAS_AUTH_AND_RESET(18) -> SMP2P ready latency */
    uint32_t glink_rx;
    uint32_t glink_tx;
    int32_t  frpc_stage;       /* FastRPC attach/listener stage */
    int32_t  cb1_bypass_bank;  /* apps-smmu bank for compute_cb1 (sid_idx=1) */
    int32_t  cb2_stage1_bank;  /* apps-smmu bank for compute_cb2 (sid_idx=2) */
    uint32_t rpc_calls;
    uint32_t listener_calls;
    uint32_t mapped_tensors;
    uint32_t mapped_bytes;
    uint32_t hvx_threads;
    uint32_t hvx_vec_bytes;
    char     status_text[96];
} YudiCdspInfo;

typedef struct {
    char     uri[128];
} YudiCdspOpenReq;

typedef struct {
    uint32_t handle;
    int32_t  dlerr;
    int32_t  retval;
    uint32_t latency_us;
} YudiCdspOpenResp;

#define YUDI_CDSP_INLINE_MAX 1024u

typedef struct {
    uint32_t handle;
    uint32_t method_id;
    uint32_t in_len;
    uint32_t out_len;
    uint64_t ext_in_iova;   /* 0 = use inline_in[]; non-zero = zero-copy tensor full_iova */
    uint64_t ext_out_iova;  /* 0 = use inline_out[]; non-zero = zero-copy tensor full_iova */
    uint8_t  inline_in[YUDI_CDSP_INLINE_MAX];
} YudiCdspInvokeReq;

typedef struct {
    int32_t  retval;
    uint32_t latency_us;
    uint32_t out_len;
    uint32_t reserved;
    uint8_t  inline_out[YUDI_CDSP_INLINE_MAX];
} YudiCdspInvokeResp;

#ifdef __cplusplus
}
#endif

#endif /* YUDI_CDSP_ABI_H */
