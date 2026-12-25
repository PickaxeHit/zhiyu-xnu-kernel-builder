/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * Freestanding Apple Device Tree (ADT) scanner and property editor.
 */
#include "adt.h"

static uint32_t le32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static uint64_t le64(const uint8_t *p)
{
    return (uint64_t)le32(p) | ((uint64_t)le32(p + 4) << 32);
}

static void put_le32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
    p[3] = (uint8_t)(v >> 24);
}

static void put_le64(uint8_t *p, uint64_t v)
{
    put_le32(p, (uint32_t)v);
    put_le32(p + 4, (uint32_t)(v >> 32));
}

static void move_mem(void *dst, const void *src, size_t n)
{
    uint8_t *d = (uint8_t *)dst;
    const uint8_t *s = (const uint8_t *)src;
    if (d == s || n == 0) return;
    if (d < s) {
        for (size_t i = 0; i < n; ++i) d[i] = s[i];
    } else {
        for (size_t i = n; i > 0; --i) d[i - 1] = s[i - 1];
    }
}

static void zero_mem(void *dst, size_t n)
{
    uint8_t *d = (uint8_t *)dst;
    for (size_t i = 0; i < n; ++i) d[i] = 0;
}

static int eq_mem(const void *a, const void *b, size_t n)
{
    const uint8_t *x = (const uint8_t *)a;
    const uint8_t *y = (const uint8_t *)b;
    for (size_t i = 0; i < n; ++i) {
        if (x[i] != y[i]) return 0;
    }
    return 1;
}

static int cstr_eq(const char *a, const char *b)
{
    while (*a && *a == *b) { ++a; ++b; }
    return *a == *b;
}

static int has_nul32(const uint8_t *p)
{
    for (size_t i = 0; i < 32U; ++i) {
        if (p[i] == 0U) return 1;
    }
    return 0;
}

static bool prop_bounds(const uint8_t *t, size_t n, size_t pos, size_t *vl, size_t *pad)
{
    if (pos > n || n - pos < 36U) return false;
    size_t l = le32(t + pos + 32U);
    size_t p = (l + 3U) & ~(size_t)3U;
    if (l > n - pos - 36U || p > n - pos - 36U) return false;
    *vl = l;
    *pad = p;
    return true;
}

static bool skip_node(const uint8_t *t, size_t n, size_t *pos, unsigned depth)
{
    if (depth > 32U || *pos > n || n - *pos < 8U) return false;
    uint32_t props = le32(t + *pos);
    uint32_t children = le32(t + *pos + 4U);
    *pos += 8U;
    for (uint32_t i = 0; i < props; ++i) {
        size_t vl, pad;
        if (!prop_bounds(t, n, *pos, &vl, &pad)) return false;
        *pos += 36U + pad;
    }
    for (uint32_t i = 0; i < children; ++i) {
        if (!skip_node(t, n, pos, depth + 1U)) return false;
    }
    return true;
}

static bool scan_node(const uint8_t *data, size_t size, size_t *off,
                      unsigned depth, unsigned parent_path, adt_slots_t *s)
{
    if (depth > 64U || *off > size || size - *off < 8U) return false;
    uint32_t props = le32(data + *off);
    uint32_t children = le32(data + *off + 4U);
    *off += 8U;
    if (props > (size - *off) / 36U) return false;

    const uint8_t *name = NULL;
    size_t name_len = 0;
    size_t cand_rd = ADT_OFFSET_NONE, cand_tc = ADT_OFFSET_NONE;
    size_t cand_addon = ADT_OFFSET_NONE, cand_pol = ADT_OFFSET_NONE;
    size_t cand_mem = ADT_OFFSET_NONE;

    for (uint32_t i = 0; i < props; ++i) {
        if (size - *off < 36U || !has_nul32(data + *off)) return false;
        const char *key = (const char *)(data + *off);
        uint32_t len = le32(data + *off + 32U);
        *off += 36U;
        if (len > size - *off) return false;

        if (cstr_eq(key, "name")) {
            if (name != NULL) return false;
            name = data + *off;
            name_len = len;
        } else if (cstr_eq(key, "RAMDisk") || cstr_eq(key, "PackedRAMDisk")) {
            if (cstr_eq(key, "PackedRAMDisk")) {
                if (s->keep_packed) return false;
                s->keep_packed = true;
            }
            if (cand_rd != ADT_OFFSET_NONE || len != 16U) return false;
            cand_rd = *off;
        } else if (cstr_eq(key, "TrustCache")) {
            if (cand_tc != ADT_OFFSET_NONE || len != 16U) return false;
            cand_tc = *off;
        } else if (cstr_eq(key, "GpuAddon")) {
            if (cand_addon != ADT_OFFSET_NONE || len != 16U) return false;
            cand_addon = *off;
        } else if (cstr_eq(key, "RootPolicies")) {
            if (cand_pol != ADT_OFFSET_NONE || len != 16U) return false;
            cand_pol = *off;
        } else if (cstr_eq(key, "darwinboot-memory-size")) {
            if (cand_mem != ADT_OFFSET_NONE || len != 8U) return false;
            cand_mem = *off;
        }

        size_t next = (*off + len + 3U) & ~(size_t)3U;
        if (next > size) return false;
        *off = next;
    }

    unsigned path = 3U;
    if (depth == 0U) path = 0U;
    else if (depth == 1U && parent_path == 0U && name && name_len == 7U && eq_mem(name, "chosen", 7U))
        path = 1U;
    else if (depth == 2U && parent_path == 1U && name && name_len == 11U && eq_mem(name, "memory-map", 11U))
        path = 2U;

    if (path == 2U && cand_rd != ADT_OFFSET_NONE) {
        if (s->ramdisk_off != ADT_OFFSET_NONE) return false;
        s->ramdisk_off = cand_rd;
    }
    if (path == 2U && cand_tc != ADT_OFFSET_NONE) {
        if (s->trust_off != ADT_OFFSET_NONE) return false;
        s->trust_off = cand_tc;
    }
    if (path == 2U && cand_addon != ADT_OFFSET_NONE) {
        if (s->addon_off != ADT_OFFSET_NONE) return false;
        s->addon_off = cand_addon;
    }
    if (cand_pol != ADT_OFFSET_NONE) {
        if (path != 2U || s->policy_off != ADT_OFFSET_NONE) return false;
        s->policy_off = cand_pol;
    }
    if (cand_mem != ADT_OFFSET_NONE) {
        if (path != 1U || s->window_size != 0U) return false;
        s->window_size = le64(data + cand_mem);
    }

    if (children > (size - *off) / 8U) return false;
    for (uint32_t i = 0; i < children; ++i) {
        if (!scan_node(data, size, off, depth + 1U, path, s)) return false;
    }
    return true;
}

bool adt_scan(const uint8_t *tree, size_t size, adt_slots_t *slots)
{
    if (!tree || !slots) return false;
    slots->ramdisk_off = ADT_OFFSET_NONE;
    slots->trust_off   = ADT_OFFSET_NONE;
    slots->addon_off   = ADT_OFFSET_NONE;
    slots->policy_off  = ADT_OFFSET_NONE;
    slots->window_size = 0;
    slots->keep_packed = false;
    size_t off = 0;
    return scan_node(tree, size, &off, 0U, 3U, slots) && off == size;
}

static bool set_node_property(uint8_t *t, size_t *tlen, size_t cap, size_t node_off,
                              const char *key, const uint8_t *val, size_t vlen)
{
    if (!t || !tlen || !key || (!val && vlen)) return false;
    size_t klen = 0;
    while (key[klen] && klen < 32U) ++klen;
    if (!klen || klen >= 32U || *tlen > cap || node_off > *tlen || *tlen - node_off < 8U || vlen > cap)
        return false;

    uint32_t props = le32(t + node_off);
    size_t np = (vlen + 3U) & ~(size_t)3U;
    size_t old_span = 0, new_span = 36U + np, pos = node_off + 8U;
    for (uint32_t i = 0; i < props; ++i) {
        size_t pl, pad;
        if (!prop_bounds(t, *tlen, pos, &pl, &pad)) return false;
        if (eq_mem(t + pos, key, klen + 1U)) {
            old_span = 36U + pad;
            break;
        }
        pos += 36U + pad;
    }
    if (new_span > old_span && new_span - old_span > cap - *tlen) return false;
    if (new_span != old_span)
        move_mem(t + pos + new_span, t + pos + old_span, *tlen - (pos + old_span));
    zero_mem(t + pos, new_span);
    move_mem(t + pos, key, klen);
    put_le32(t + pos + 32U, (uint32_t)vlen);
    if (vlen) move_mem(t + pos + 36U, val, vlen);
    if (!old_span) put_le32(t + node_off, props + 1U);
    *tlen = *tlen - old_span + new_span;
    return true;
}

bool adt_set_root_property(uint8_t *tree, size_t *tlen, size_t cap,
                           const char *key, const uint8_t *val, size_t vlen)
{
    return set_node_property(tree, tlen, cap, 0U, key, val, vlen);
}

static bool find_chosen_node(const uint8_t *t, size_t tlen, size_t *out_off)
{
    if (!t || tlen < 8U) return false;
    uint32_t props = le32(t), children = le32(t + 4U);
    size_t pos = 8U, pl, pad;
    for (uint32_t i = 0; i < props; ++i) {
        if (!prop_bounds(t, tlen, pos, &pl, &pad)) return false;
        pos += 36U + pad;
    }
    for (uint32_t c = 0; c < children; ++c) {
        size_t child_off = pos;
        if (tlen - pos < 8U) return false;
        uint32_t cprops = le32(t + pos);
        size_t scan = pos + 8U;
        for (uint32_t i = 0; i < cprops; ++i) {
            if (!prop_bounds(t, tlen, scan, &pl, &pad)) return false;
            if (eq_mem(t + scan, "name", 5U) && pl == 7U && eq_mem(t + scan + 36U, "chosen", 7U)) {
                *out_off = child_off;
                return true;
            }
            scan += 36U + pad;
        }
        if (!skip_node(t, tlen, &pos, 1U)) return false;
    }
    return false;
}

bool adt_set_chosen_property(uint8_t *tree, size_t *tlen, size_t cap,
                             const char *key, const uint8_t *val, size_t vlen)
{
    size_t chosen_off = 0;
    if (!tlen || *tlen > cap || !find_chosen_node(tree, *tlen, &chosen_off)) return false;
    return set_node_property(tree, tlen, cap, chosen_off, key, val, vlen);
}

uint8_t *adt_find_chosen_property(uint8_t *tree, size_t tlen, const char *key, size_t *out_len)
{
    size_t chosen_off = 0;
    if (!key || !find_chosen_node(tree, tlen, &chosen_off)) return NULL;
    size_t klen = 0;
    while (key[klen] && klen < 32U) ++klen;
    if (!klen || klen >= 32U) return NULL;
    uint32_t props = le32(tree + chosen_off);
    size_t pos = chosen_off + 8U, pl, pad;
    for (uint32_t i = 0; i < props; ++i) {
        if (!prop_bounds(tree, tlen, pos, &pl, &pad)) return NULL;
        if (eq_mem(tree + pos, key, klen + 1U)) {
            if (out_len) *out_len = pl;
            return tree + pos + 36U;
        }
        pos += 36U + pad;
    }
    return NULL;
}

void adt_write_range(uint8_t *tree, size_t offset, uint64_t base, uint64_t size)
{
    put_le64(tree + offset, base);
    put_le64(tree + offset + 8U, size);
}
