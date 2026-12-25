// SPDX-License-Identifier: BSD-2-Clause-Patent
// Minimal XNU 27.3 (26C62 / arm64e) BSD/Mach private ABI declarations so QbtTty.c,
// Sm8750Dwc3, Sm8750WifiEthernet, and Sm8750AirLink compile cleanly against MacOSX SDK
// without requiring XNU internal headers.
// All struct sizes are verified against XNU 27.3 (arm64e) and compiled kext objects.
#pragma once

#include <stdint.h>
#include <sys/types.h>
#include <net/if.h>
#include <net/kpi_interface.h>
#include <kern/task.h>

#ifdef __cplusplus
extern "C" {
#endif

/* bsd/sys/msgbuf.h */
#define MAX_MSG_BSIZE (1 * 1024 * 1024)
#define MSG_MAGIC     0x063061
struct msgbuf {
    int   msg_magic;
    int   msg_size;
    int   msg_bufx;
    int   msg_bufr;
    char *msg_bufc;
};
extern struct msgbuf *msgbufp;

/* bsd/sys/select.h: verified sizeof(struct selinfo) == 56 (0x38) on arm64e XNU 27.3 */
struct selinfo {
    uint64_t opaque[7];
};

/* osfmk/kern/lock_types.h: verified sizeof(lck_mtx_t) == 16 (0x10) on arm64e XNU 27.3 */
#ifdef __APPLE_API_PRIVATE
struct __lck_mtx_t__ {
    uint64_t opaque[2];
};
#endif

/* bsd/sys/conf.h */
struct cdevsw;
extern int cdevsw_setkqueueok(int, const struct cdevsw *, int);

/* bsd/net/if.h */
#ifndef _IFMEDIAREQ_DEFINED
#define _IFMEDIAREQ_DEFINED
#pragma pack(4)
struct ifmediareq {
    char  ifm_name[IFNAMSIZ];
    int   ifm_current;
    int   ifm_mask;
    int   ifm_status;
    int   ifm_active;
    int   ifm_count;
    int  *ifm_ulist;
};
#pragma pack()
#endif

/* bsd/net/kpi_interface.h */
typedef u_int32_t ifnet_ctl_cmd_t;
typedef u_int32_t ifnet_subfamily_t;
extern ifnet_subfamily_t ifnet_subfamily(ifnet_t interface);

/* osfmk/kern/cs_blobs.h */
#ifndef CS_VALID
#define CS_VALID 0x00000001
#endif

/* osfmk/kern/task.h */
extern void *get_bsdtask_info(task_t t);

#ifdef __cplusplus
}
#endif
