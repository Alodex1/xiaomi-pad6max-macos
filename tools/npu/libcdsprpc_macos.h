/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Clean-room macOS userspace Qualcomm FastRPC / Hexagon v69 CDSP NPU client API
 * over IOService "YudiCdspNpu" ("YudiCdspNpuUserClient"). */
#ifndef LIBCDSPRPC_MACOS_H
#define LIBCDSPRPC_MACOS_H

#include <stddef.h>
#include <stdint.h>
#include "../../package/YudiCdspAbi.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef uint64_t remote_handle64;

int   yudi_npu_get_info(YudiCdspInfo *out_info);
int   yudi_npu_start(int32_t *out_stage);
int   yudi_npu_ping(uint32_t *out_latency_us, uint32_t *out_handle, int32_t *out_rv);

/* Zero-copy Stage-1 SMMU shared tensor memory (mapped into both userspace VA and CDSP compute_cb2) */
void *rpcmem_alloc_macos(size_t bytes, uint32_t *out_slot, uint64_t *out_full_iova, size_t *out_aligned_bytes);
void  rpcmem_free_macos(void *va);
uint64_t rpcmem_to_iova_macos(const void *va);

/* Standard FastRPC-compatible handle open & invoke */
int   remote_handle64_open_macos(const char *uri, remote_handle64 *out_h, uint32_t *out_us);
int   remote_handle64_invoke_macos(remote_handle64 h, uint32_t method_id,
                                   const void *in_buf, uint32_t in_len,
                                   void *out_buf, uint32_t out_len,
                                   int32_t *out_dsp_rv, uint32_t *out_us);

#ifdef __cplusplus
}
#endif

#endif /* LIBCDSPRPC_MACOS_H */
