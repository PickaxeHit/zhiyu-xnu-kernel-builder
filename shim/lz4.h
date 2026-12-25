/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef ZHIYU_LZ4_H
#define ZHIYU_LZ4_H

#include <stddef.h>
#include <stdint.h>
#include <stdbool.h>

/*
 * Decompress a standard LZ4 frame [src, src + src_len) into [dst, dst + dst_len).
 * Strict-alignment safe and freestanding (no libc dependency).
 * Returns true iff the frame is valid and produces exactly dst_len bytes.
 */
bool zhiyu_lz4_decompress_frame(const uint8_t *src, size_t src_len,
                                uint8_t *dst, size_t dst_len);

#endif /* ZHIYU_LZ4_H */
