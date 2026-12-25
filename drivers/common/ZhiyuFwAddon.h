// SPDX-License-Identifier: BSD-2-Clause-Patent
// In-kernel firmware loader backed by the ZHYB /chosen/memory-map "GpuAddon" slot
// (NGPUADD2 zlib-compressed container, shared cleanly with Sm8750Sensors).
// Eliminates userspace firmware delivery daemons (adreno-firmware, wcn7860-firmware, etc.).
#pragma once

#include <IOKit/IODeviceTreeSupport.h>
#include <IOKit/IOLib.h>
#include <IOKit/IORegistryEntry.h>
#include <libkern/c++/OSData.h>
#include <libkern/zlib.h>
#include <machine/machine_routines.h>
#include <stdint.h>
#include <string.h>

extern "C" unsigned long gPhysBase;
extern "C" unsigned long gPhysSize;

namespace zhiyufw {

static constexpr uint32_t kHeaderBytes = 24;
static constexpr uint32_t kEntryBytes = 24;
static constexpr uint32_t kMaxPath = 160;
static constexpr uint32_t kMaxEntries = 4096;
static constexpr uint64_t kMaxAddonBytes = 64ULL << 20;
static constexpr uint64_t kMaxFileBytes = 16ULL << 20;

struct AddonEntry {
    const char *path;
    uint32_t mode;
    uint64_t size;
    uint64_t compressed;
    const uint8_t *data;
};

inline uint32_t rd32(const uint8_t *p)
{
    return uint32_t(p[0]) | (uint32_t(p[1]) << 8) | (uint32_t(p[2]) << 16) | (uint32_t(p[3]) << 24);
}

inline uint64_t rd64(const uint8_t *p)
{
    return uint64_t(rd32(p)) | (uint64_t(rd32(p + 4)) << 32);
}

inline bool findEntry(const uint8_t *blob, uint64_t length, const char *path, AddonEntry *out)
{
    static constexpr char kMagic[8] = {'N', 'G', 'P', 'U', 'A', 'D', 'D', '2'};
    if (!blob || !path || length < kHeaderBytes || length > kMaxAddonBytes) return false;
    if (memcmp(blob, kMagic, 8) != 0) return false;
    const uint32_t count = rd32(blob + 8);
    if (rd32(blob + 12) != 0 || rd64(blob + 16) != length || count > kMaxEntries) return false;
    uint64_t at = kHeaderBytes;
    bool found = false;
    for (uint32_t i = 0; i < count; ++i) {
        if (length - at < kEntryBytes) return false;
        const uint32_t nameBytes = rd32(blob + at);
        const uint32_t mode = rd32(blob + at + 4);
        const uint64_t size = rd64(blob + at + 8);
        const uint64_t compressed = rd64(blob + at + 16);
        at += kEntryBytes;
        if (nameBytes < 2 || nameBytes > kMaxPath) return false;
        const uint64_t namePadded = (nameBytes + 7ULL) & ~7ULL;
        if (length - at < namePadded) return false;
        const char *name = reinterpret_cast<const char *>(blob + at);
        if (name[nameBytes - 1] != '\0') return false;
        at += namePadded;
        const uint64_t streamPadded = (compressed + 7ULL) & ~7ULL;
        if (compressed > length - at || streamPadded > length - at) return false;
        if (!found && strcmp(name, path) == 0) {
            found = true;
            if (out) {
                out->path = name;
                out->mode = mode;
                out->size = size;
                out->compressed = compressed;
                out->data = blob + at;
            }
        }
        at += streamPadded;
    }
    return at == length && found;
}

inline voidpf zAlloc(voidpf, uInt items, uInt size)
{
    const uint64_t bytes = uint64_t(items) * size;
    if (!bytes || bytes > (16ULL << 20)) return Z_NULL;
    auto *p = static_cast<uint64_t *>(IOMallocData(size_t(bytes) + 16));
    if (!p) return Z_NULL;
    p[0] = bytes + 16;
    return p + 2;
}

inline void zFree(voidpf, voidpf address)
{
    if (!address) return;
    auto *p = static_cast<uint64_t *>(address) - 2;
    IOFreeData(p, size_t(p[0]));
}

inline bool inflateEntry(const AddonEntry &e, uint8_t *out)
{
    z_stream z;
    bzero(&z, sizeof(z));
    z.zalloc = zAlloc;
    z.zfree = zFree;
    z.next_in = const_cast<Bytef *>(e.data);
    z.avail_in = uInt(e.compressed);
    z.next_out = out;
    z.avail_out = uInt(e.size);
    if (inflateInit(&z) != Z_OK) return false;
    const int rc = inflate(&z, Z_FINISH);
    const bool ok = (rc == Z_STREAM_END && z.total_out == e.size);
    inflateEnd(&z);
    return ok;
}

inline bool getAddonBlob(const uint8_t **blobOut, uint64_t *lenOut)
{
    IORegistryEntry *map = IORegistryEntry::fromPath("/chosen/memory-map", gIODTPlane);
    OSData *range = map ? OSDynamicCast(OSData, map->getProperty("GpuAddon")) : nullptr;
    uint64_t pa = 0, bytes = 0;
    if (range && range->getLength() == 16) {
        memcpy(&pa, range->getBytesNoCopy(), 8);
        memcpy(&bytes, static_cast<const uint8_t *>(range->getBytesNoCopy()) + 8, 8);
    }
    OSSafeReleaseNULL(map);
    if (!pa || !bytes || bytes > kMaxAddonBytes) return false;
    if (pa < uint64_t(gPhysBase) || pa - uint64_t(gPhysBase) > uint64_t(gPhysSize) ||
        bytes > uint64_t(gPhysSize) - (pa - uint64_t(gPhysBase))) {
        return false;
    }
    const auto *blob = reinterpret_cast<const uint8_t *>(ml_static_ptovirt(vm_offset_t(pa)));
    if (!blob) return false;
    *blobOut = blob;
    *lenOut = bytes;
    return true;
}

// Inflate a named firmware blob from /chosen/memory-map/GpuAddon into a newly retained OSData*.
// Caller must release() the returned OSData*. Returns nullptr if addon is absent or entry missing/corrupt.
inline OSData *loadAsOSData(const char *path)
{
    const uint8_t *blob = nullptr;
    uint64_t len = 0;
    if (!getAddonBlob(&blob, &len)) return nullptr;
    AddonEntry e{};
    if (!findEntry(blob, len, path, &e) || !e.size || e.size > kMaxFileBytes) return nullptr;
    auto *buf = static_cast<uint8_t *>(IOMallocData(size_t(e.size)));
    if (!buf) return nullptr;
    const bool ok = inflateEntry(e, buf);
    OSData *data = ok ? OSData::withBytes(buf, uint32_t(e.size)) : nullptr;
    IOFreeData(buf, size_t(e.size));
    return data;
}

} // namespace zhiyufw
