/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef ZHIYU_ADT_H
#define ZHIYU_ADT_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

#define ADT_OFFSET_NONE ((size_t)~(size_t)0)

typedef struct {
    size_t   ramdisk_off;
    size_t   trust_off;
    size_t   addon_off;
    size_t   policy_off;
    uint64_t window_size;
    bool     keep_packed;
} adt_slots_t;

/* Scan and validate an Apple Device Tree, returning memory-map slot offsets. */
bool adt_scan(const uint8_t *tree, size_t size, adt_slots_t *slots);

/* Insert or replace a property on ADT root (/). */
bool adt_set_root_property(uint8_t *tree, size_t *tlen, size_t cap,
                           const char *key, const uint8_t *val, size_t vlen);

/* Insert or replace a property on ADT /chosen. */
bool adt_set_chosen_property(uint8_t *tree, size_t *tlen, size_t cap,
                             const char *key, const uint8_t *val, size_t vlen);

/* Find an existing property value in /chosen. */
uint8_t *adt_find_chosen_property(uint8_t *tree, size_t tlen, const char *key, size_t *out_len);

/* Write a (base, size) little-endian pair at a previously discovered memory-map slot offset. */
void adt_write_range(uint8_t *tree, size_t offset, uint64_t base, uint64_t size);

#endif /* ZHIYU_ADT_H */
