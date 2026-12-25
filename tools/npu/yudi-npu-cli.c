/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* yudi-npu-cli: userspace Hexagon v69 CDSP NPU diagnostic & zero-copy tensor benchmark CLI. */

#include "libcdsprpc_macos.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void print_info(const YudiCdspInfo *i)
{
    printf("YudiCdspNpu (Hexagon v%x HTP + %ux%uB HVX):\n",
           i->arch_version, i->hvx_threads, i->hvx_vec_bytes);
    printf("  dsp_stage       : %d (err=%d, slave=0x%x)\n", i->dsp_stage, i->last_error, i->slave_bits);
    printf("  firmware        : %u KiB (ready in %u ms)\n", i->fw_kb, i->ready_ms);
    printf("  glink_rx_tx     : rx=%u tx=%u\n", i->glink_rx, i->glink_tx);
    printf("  fastrpc_stage   : %d (rpc_calls=%u, listener_calls=%u)\n",
           i->frpc_stage, i->rpc_calls, i->listener_calls);
    printf("  apps_smmu       : compute_cb1(bypass)=bank %d, compute_cb2(stage1)=bank %d\n",
           i->cb1_bypass_bank, i->cb2_stage1_bank);
    printf("  mapped_tensors  : %u (%u KiB)\n", i->mapped_tensors, i->mapped_bytes / 1024u);
    printf("  status          : %s\n", i->status_text);
}

int main(int argc, char **argv)
{
    const char *cmd = (argc >= 2) ? argv[1] : "status";
    if (!strcmp(cmd, "status") || !strcmp(cmd, "info")) {
        YudiCdspInfo info;
        int rc = yudi_npu_get_info(&info);
        if (rc != 0) {
            fprintf(stderr, "error: YudiCdspNpu IOService not reachable (rc=%d)\n", rc);
            return 1;
        }
        print_info(&info);
        return 0;
    }
    if (!strcmp(cmd, "start")) {
        int32_t st = 0;
        int rc = yudi_npu_start(&st);
        printf("yudi_npu_start: rc=%d stage=%d\n", rc, st);
        return rc == 0 ? 0 : 1;
    }
    if (!strcmp(cmd, "ping") || !strcmp(cmd, "bench")) {
        uint32_t us = 0, handle = 0;
        int32_t rv = 0;
        int rc = yudi_npu_ping(&us, &handle, &rv);
        printf("FastRPC ping: rc=%d latency=%u us handle=0x%x rv=%d\n", rc, us, handle, rv);
        if (rc != 0) return 1;

        uint32_t slot = 0;
        uint64_t iova = 0;
        size_t aligned = 0;
        uint8_t *tensor = (uint8_t *)rpcmem_alloc_macos(1024 * 1024, &slot, &iova, &aligned);
        if (!tensor) {
            fprintf(stderr, "error: Stage-1 compute_cb2 zero-copy tensor alloc failed\n");
            return 1;
        }
        for (size_t k = 0; k < aligned; k += 4096) tensor[k] = (uint8_t)(k >> 12);
        printf("Zero-copy Stage-1 SMMU tensor: va=%p slot=%u iova=0x%llx bytes=%zu KiB\n",
               (void *)tensor, slot, (unsigned long long)iova, aligned / 1024u);
        rpcmem_free_macos(tensor);

        YudiCdspInfo info;
        if (yudi_npu_get_info(&info) == 0) print_info(&info);
        return 0;
    }
    fprintf(stderr, "usage: %s [status|start|ping|bench]\n", argv[0]);
    return 2;
}
