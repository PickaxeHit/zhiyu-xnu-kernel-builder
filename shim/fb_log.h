/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef ZHIYU_FB_LOG_H
#define ZHIYU_FB_LOG_H

#include <stdint.h>

void fb_init(uint64_t base, uint32_t width, uint32_t height, uint32_t stride_bytes);
void fb_banner(uint32_t argb);
void fb_puts(const char *s);
void fb_put_hex64(uint64_t v);
void fb_log_kv(const char *key, uint64_t val);
void fb_log_line(const char *msg);

#endif /* ZHIYU_FB_LOG_H */
