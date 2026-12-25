// SPDX-License-Identifier: BSD-2-Clause-Patent
// Read-only ext4 parser for Lenovo TB378FC (zhiyu) Android `persist` partition.
// Extracts factory Bluetooth (/bd_addr.bin) and Wi-Fi (/peach_v2/wlan_mac.bin,
// fallback /wlan_mac.bin, or bt_mac + 1) MAC addresses matching linux-zhiyu's
// initramfs-src/fs/init logic.
#pragma once

#include <stddef.h>
#include <stdint.h>
#include <string.h>

namespace zhiyu_persist {

constexpr uint32_t kMaxScratchBlock = 4096U;
constexpr uint32_t kMaxFileBytes = 4096U;
constexpr uint32_t kMaxDirBlocks = 64U;
constexpr uint16_t kExt4Magic = 0xEF53U;
constexpr uint16_t kExtentMagic = 0xF30AU;
constexpr uint16_t kMaxExtentDepth = 5U;
constexpr uint32_t kIncompat64Bit = 0x80U;
constexpr uint32_t kInodeEncryptFlag = 0x800U;
constexpr uint32_t kInodeExtentsFlag = 0x80000U;
constexpr uint32_t kInodeInlineDataFlag = 0x10000000U;
constexpr uint16_t kModeTypeMask = 0xF000U;
constexpr uint16_t kModeDir = 0x4000U;
constexpr uint16_t kModeReg = 0x8000U;
constexpr uint32_t kRootInode = 2U;

using ReadBlockFn = bool (*)(void *ctx, uint64_t rel4kLba, uint8_t dst[4096]);

// 16 KiB working buffer; callers in kernel space must heap-allocate this
// (e.g. IOMallocZero) to stay well within XNU's 16 KiB kernel stack.
struct Scratch {
  uint8_t blk[kMaxScratchBlock];
  uint8_t dir[kMaxScratchBlock];
  uint8_t ext[kMaxScratchBlock];
  uint8_t file[kMaxFileBytes];
};

struct PersistMacResult {
  bool hasWifi;
  bool hasBt;
  bool wifiFromFile;
  uint8_t wifiMac[6];
  uint8_t btMac[6];
  const char *status;
};

namespace detail {

inline uint16_t le16(const uint8_t *p)
{
  return static_cast<uint16_t>(p[0]) | (static_cast<uint16_t>(p[1]) << 8);
}

inline uint32_t le32(const uint8_t *p)
{
  return static_cast<uint32_t>(p[0]) |
         (static_cast<uint32_t>(p[1]) << 8) |
         (static_cast<uint32_t>(p[2]) << 16) |
         (static_cast<uint32_t>(p[3]) << 24);
}

inline uint64_t le64_lohi(uint32_t lo, uint32_t hi)
{
  return static_cast<uint64_t>(lo) | (static_cast<uint64_t>(hi) << 32);
}

inline int hexVal(uint8_t c)
{
  if (c >= '0' && c <= '9') return static_cast<int>(c - '0');
  if (c >= 'a' && c <= 'f') return static_cast<int>(c - 'a' + 10);
  if (c >= 'A' && c <= 'F') return static_cast<int>(c - 'A' + 10);
  return -1;
}

inline bool isSpace(uint8_t c)
{
  return c == ' ' || c == '\t' || c == '\r' || c == '\n';
}

inline bool parseHexByte(const uint8_t *p, uint8_t *out)
{
  const int hi = hexVal(p[0]);
  const int lo = hexVal(p[1]);
  if (hi < 0 || lo < 0) return false;
  *out = static_cast<uint8_t>((hi << 4) | lo);
  return true;
}

struct FsInfo {
  uint64_t partBlocks4k;
  ReadBlockFn read4k;
  void *ctx;
  Scratch *scratch;

  uint32_t blockSize;
  uint32_t subPer4k;
  uint64_t blocksCount;
  uint32_t inodesCount;
  uint32_t blocksPerGroup;
  uint32_t inodesPerGroup;
  uint32_t inodeSize;
  uint32_t descSize;
  uint32_t bgdtFirstBlock;
  uint32_t groupsCount;
};

struct Inode {
  uint16_t mode;
  uint32_t sizeLo;
  uint32_t sizeHigh;
  uint32_t flags;
  uint8_t block[60];
};

inline bool readFsBlock(const FsInfo &fs, uint64_t fsBlk, uint8_t *dst)
{
  if (fsBlk >= fs.blocksCount) return false;
  if (fs.blockSize == kMaxScratchBlock) {
    return fs.read4k(fs.ctx, fsBlk, dst);
  }
  const uint64_t rel4k = fsBlk / fs.subPer4k;
  if (rel4k >= fs.partBlocks4k) return false;
  const uint32_t subOff = static_cast<uint32_t>(fsBlk % fs.subPer4k) * fs.blockSize;
  if (!fs.read4k(fs.ctx, rel4k, fs.scratch->blk)) return false;
  memcpy(dst, fs.scratch->blk + subOff, fs.blockSize);
  return true;
}

inline bool parseSuperblock(FsInfo &fs, const char **status)
{
  if (fs.partBlocks4k == 0U || !fs.read4k || !fs.scratch) {
    *status = "invalid-args";
    return false;
  }
  if (!fs.read4k(fs.ctx, 0U, fs.scratch->blk)) {
    *status = "sb-read-error";
    return false;
  }
  const uint8_t *sb = fs.scratch->blk + 1024U;
  if (le16(sb + 0x38U) != kExt4Magic) {
    *status = "bad-ext4-magic";
    return false;
  }
  const uint32_t logBlk = le32(sb + 0x18U);
  if (logBlk > 2U) {
    *status = "unsupported-block-size";
    return false;
  }
  fs.blockSize = 1024U << logBlk;
  fs.subPer4k = kMaxScratchBlock / fs.blockSize;
  if (fs.partBlocks4k > (UINT64_MAX / fs.subPer4k)) {
    *status = "part-size-overflow";
    return false;
  }
  const uint64_t partFsBlocks = fs.partBlocks4k * fs.subPer4k;

  const uint32_t firstDataBlock = le32(sb + 0x14U);
  const uint32_t revLevel = le32(sb + 0x4CU);
  const uint32_t incompat = le32(sb + 0x60U);
  const bool is64Bit = (incompat & kIncompat64Bit) != 0U;

  fs.inodesCount = le32(sb + 0x00U);
  fs.blocksPerGroup = le32(sb + 0x20U);
  fs.inodesPerGroup = le32(sb + 0x28U);
  uint64_t sbBlocks = le32(sb + 0x04U);
  if (is64Bit) {
    sbBlocks |= static_cast<uint64_t>(le32(sb + 0x150U)) << 32;
  }
  if (sbBlocks == 0U || fs.inodesCount == 0U ||
      fs.blocksPerGroup == 0U || fs.inodesPerGroup == 0U) {
    *status = "bad-superblock-geometry";
    return false;
  }
  if (firstDataBlock >= partFsBlocks || firstDataBlock > 1U) {
    *status = "bad-first-data-block";
    return false;
  }
  fs.blocksCount = sbBlocks < partFsBlocks ? sbBlocks : partFsBlocks;
  if (fs.blocksCount <= firstDataBlock) {
    *status = "bad-first-data-block";
    return false;
  }

  if (revLevel >= 1U) {
    fs.inodeSize = le16(sb + 0x58U);
  } else {
    fs.inodeSize = 128U;
  }
  if (fs.inodeSize < 128U || fs.inodeSize > fs.blockSize || (fs.inodeSize % 128U) != 0U) {
    *status = "bad-inode-size";
    return false;
  }

  fs.descSize = 32U;
  if (is64Bit) {
    const uint16_t rawDesc = le16(sb + 0xFEU);
    if (rawDesc >= 32U) {
      if (rawDesc > fs.blockSize) {
        *status = "bad-desc-size";
        return false;
      }
      fs.descSize = rawDesc;
    }
  }

  fs.bgdtFirstBlock = (fs.blockSize == 1024U) ? 2U : 1U;
  if (firstDataBlock + 1U != fs.bgdtFirstBlock) {
    *status = "bad-bgdt-offset";
    return false;
  }
  fs.groupsCount = static_cast<uint32_t>(
      ((fs.inodesCount - 1U) / fs.inodesPerGroup) + 1U);
  const uint64_t blkGroups = ((fs.blocksCount - firstDataBlock - 1U) / fs.blocksPerGroup) + 1U;
  if (static_cast<uint64_t>(fs.groupsCount) > blkGroups) {
    *status = "bad-group-count";
    return false;
  }
  return true;
}

inline bool readInode(const FsInfo &fs, uint32_t ino, Inode *out)
{
  if (ino == 0U || ino > fs.inodesCount || !out) return false;
  const uint32_t group = (ino - 1U) / fs.inodesPerGroup;
  const uint32_t index = (ino - 1U) % fs.inodesPerGroup;
  if (group >= fs.groupsCount) return false;

  const uint64_t gdByteOff = static_cast<uint64_t>(group) * fs.descSize;
  const uint64_t gdBlock = static_cast<uint64_t>(fs.bgdtFirstBlock) + (gdByteOff / fs.blockSize);
  const uint32_t gdOff = static_cast<uint32_t>(gdByteOff % fs.blockSize);
  if (gdOff + fs.descSize > fs.blockSize) return false;
  if (!readFsBlock(fs, gdBlock, fs.scratch->ext)) return false;

  const uint8_t *gd = fs.scratch->ext + gdOff;
  const uint32_t itableLo = le32(gd + 0x08U);
  const uint32_t itableHi = (fs.descSize >= 64U) ? le32(gd + 0x28U) : 0U;
  const uint64_t itableBlk = le64_lohi(itableLo, itableHi);

  const uint64_t inoByteOff = static_cast<uint64_t>(index) * fs.inodeSize;
  const uint64_t inoBlock = itableBlk + (inoByteOff / fs.blockSize);
  const uint32_t inoOff = static_cast<uint32_t>(inoByteOff % fs.blockSize);
  if (inoOff + 128U > fs.blockSize) return false;
  if (!readFsBlock(fs, inoBlock, fs.scratch->ext)) return false;

  const uint8_t *raw = fs.scratch->ext + inoOff;
  out->mode = le16(raw + 0x00U);
  out->sizeLo = le32(raw + 0x04U);
  out->flags = le32(raw + 0x20U);
  out->sizeHigh = le32(raw + 0x6CU);
  memcpy(out->block, raw + 0x28U, 60U);

  if ((out->flags & (kInodeEncryptFlag | kInodeInlineDataFlag)) != 0U) return false;
  return true;
}

// Resolves logical block `lblk` of `inode` to physical FS block `*outPhys`.
// Returns true with `*outPhys == 0` for sparse holes; false on error/corruption.
inline bool resolveBlock(const FsInfo &fs, const Inode &inode, uint32_t lblk, uint64_t *outPhys)
{
  *outPhys = 0U;
  if ((inode.flags & kInodeExtentsFlag) != 0U) {
    const uint8_t *node = inode.block;
    uint32_t nodeSize = 60U;
    uint16_t expectedDepth = 0U;

    for (uint16_t step = 0U; step <= kMaxExtentDepth; ++step) {
      if (nodeSize < 12U) return false;
      const uint16_t magic = le16(node + 0x00U);
      const uint16_t entries = le16(node + 0x02U);
      const uint16_t maxEntries = le16(node + 0x04U);
      const uint16_t depth = le16(node + 0x06U);
      if (magic != kExtentMagic || depth > kMaxExtentDepth) return false;
      if (step > 0U && depth != expectedDepth) return false;
      if (entries > maxEntries) return false;
      if (12U + static_cast<uint32_t>(maxEntries) * 12U > nodeSize) return false;

      if (depth == 0U) {
        for (uint16_t i = 0U; i < entries; ++i) {
          const uint8_t *ext = node + 12U + static_cast<uint32_t>(i) * 12U;
          const uint32_t eeBlock = le32(ext + 0x00U);
          const uint16_t eeLen = le16(ext + 0x04U);
          const uint16_t eeStartHi = le16(ext + 0x06U);
          const uint32_t eeStartLo = le32(ext + 0x08U);
          if (eeLen == 0U || eeLen > 32768U) continue;  // unwritten or invalid
          if (lblk >= eeBlock && (lblk - eeBlock) < eeLen) {
            const uint64_t start = le64_lohi(eeStartLo, eeStartHi);
            const uint64_t phys = start + static_cast<uint64_t>(lblk - eeBlock);
            if (phys < start || phys >= fs.blocksCount) return false;
            *outPhys = phys;
            return true;
          }
        }
        *outPhys = 0U;
        return true;
      }

      if (entries == 0U) return false;
      bool found = false;
      uint64_t nextBlk = 0U;
      for (uint16_t i = 0U; i < entries; ++i) {
        const uint8_t *idx = node + 12U + static_cast<uint32_t>(i) * 12U;
        const uint32_t eiBlock = le32(idx + 0x00U);
        if (eiBlock <= lblk) {
          const uint32_t leafLo = le32(idx + 0x04U);
          const uint16_t leafHi = le16(idx + 0x08U);
          nextBlk = le64_lohi(leafLo, leafHi);
          found = true;
        } else {
          break;
        }
      }
      if (!found || nextBlk == 0U || nextBlk >= fs.blocksCount) return false;
      expectedDepth = static_cast<uint16_t>(depth - 1U);
      if (!readFsBlock(fs, nextBlk, fs.scratch->ext)) return false;
      node = fs.scratch->ext;
      nodeSize = fs.blockSize;
    }
    return false;
  }

  // Legacy direct + single-indirect block pointers.
  const uint32_t ptrsPerBlock = fs.blockSize / 4U;
  if (lblk < 12U) {
    const uint32_t phys = le32(inode.block + lblk * 4U);
    if (phys == 0U) {
      *outPhys = 0U;
      return true;
    }
    if (phys >= fs.blocksCount) return false;
    *outPhys = phys;
    return true;
  }
  if (lblk < 12U + ptrsPerBlock) {
    const uint32_t indBlk = le32(inode.block + 12U * 4U);
    if (indBlk == 0U) {
      *outPhys = 0U;
      return true;
    }
    if (indBlk >= fs.blocksCount) return false;
    if (!readFsBlock(fs, indBlk, fs.scratch->ext)) return false;
    const uint32_t phys = le32(fs.scratch->ext + (lblk - 12U) * 4U);
    if (phys == 0U) {
      *outPhys = 0U;
      return true;
    }
    if (phys >= fs.blocksCount) return false;
    *outPhys = phys;
    return true;
  }
  return false;
}

inline bool dirLookup(const FsInfo &fs, const Inode &dirInode, const char *name, uint32_t *outIno)
{
  *outIno = 0U;
  if ((dirInode.mode & kModeTypeMask) != kModeDir) return false;
  const size_t nameLen = strlen(name);
  if (nameLen == 0U || nameLen > 255U) return false;

  uint32_t numBlocks = (dirInode.sizeLo + fs.blockSize - 1U) / fs.blockSize;
  if (numBlocks > kMaxDirBlocks) numBlocks = kMaxDirBlocks;

  for (uint32_t lblk = 0U; lblk < numBlocks; ++lblk) {
    uint64_t phys = 0U;
    if (!resolveBlock(fs, dirInode, lblk, &phys)) return false;
    if (phys == 0U) continue;
    if (!readFsBlock(fs, phys, fs.scratch->dir)) return false;

    uint32_t off = 0U;
    while (off < fs.blockSize) {
      if (fs.blockSize - off < 8U) return false;
      const uint8_t *de = fs.scratch->dir + off;
      const uint32_t entryIno = le32(de + 0x00U);
      const uint16_t recLen = le16(de + 0x04U);
      const uint8_t entryNameLen = de[6];
      const uint8_t fileType = de[7];
      if (recLen < 8U || (recLen & 3U) != 0U || recLen > fs.blockSize - off) return false;
      if (8U + static_cast<uint32_t>(entryNameLen) > recLen) return false;
      if (entryIno != 0U && fileType != 0xDEU &&
          entryNameLen == nameLen &&
          memcmp(de + 8U, name, nameLen) == 0) {
        if (entryIno > fs.inodesCount) return false;
        *outIno = entryIno;
        return true;
      }
      off += recLen;
    }
  }
  return false;
}

inline bool readRegularFile(const FsInfo &fs, uint32_t ino, size_t *outLen)
{
  *outLen = 0U;
  Inode inode;
  if (!readInode(fs, ino, &inode)) return false;
  if ((inode.mode & kModeTypeMask) != kModeReg) return false;

  uint32_t want = inode.sizeLo;
  if (inode.sizeHigh != 0U || want > kMaxFileBytes) want = kMaxFileBytes;
  memset(fs.scratch->file, 0, kMaxFileBytes);

  uint32_t copied = 0U;
  for (uint32_t lblk = 0U; copied < want; ++lblk) {
    uint64_t phys = 0U;
    if (!resolveBlock(fs, inode, lblk, &phys)) return false;
    const uint32_t chunk = (want - copied) < fs.blockSize ? (want - copied) : fs.blockSize;
    if (phys != 0U) {
      if (!readFsBlock(fs, phys, fs.scratch->dir)) return false;
      memcpy(fs.scratch->file + copied, fs.scratch->dir, chunk);
    }
    copied += chunk;
  }
  *outLen = copied;
  return true;
}

inline bool lookupPath(const FsInfo &fs, const char *const *components, size_t count, uint32_t *outIno)
{
  uint32_t cur = kRootInode;
  for (size_t i = 0U; i < count; ++i) {
    Inode dirInode;
    if (!readInode(fs, cur, &dirInode)) return false;
    uint32_t next = 0U;
    if (!dirLookup(fs, dirInode, components[i], &next)) return false;
    cur = next;
  }
  *outIno = cur;
  return true;
}

}  // namespace detail

inline bool macValid(const uint8_t mac[6])
{
  if (!mac || (mac[0] & 1U) != 0U) return false;
  bool allZero = true;
  bool allOnes = true;
  for (unsigned i = 0U; i < 6U; ++i) {
    allZero = allZero && (mac[i] == 0x00U);
    allOnes = allOnes && (mac[i] == 0xFFU);
  }
  return !allZero && !allOnes;
}

inline bool parseMac17(const uint8_t *s, uint8_t out[6])
{
  uint8_t tmp[6];
  for (unsigned i = 0U; i < 6U; ++i) {
    if (!detail::parseHexByte(s + i * 3U, &tmp[i])) return false;
    if (i < 5U && s[i * 3U + 2U] != ':' && s[i * 3U + 2U] != '-') return false;
  }
  if (!macValid(tmp)) return false;
  memcpy(out, tmp, 6U);
  return true;
}

inline bool parseMac12(const uint8_t *s, uint8_t out[6])
{
  uint8_t tmp[6];
  for (unsigned i = 0U; i < 6U; ++i) {
    if (!detail::parseHexByte(s + i * 2U, &tmp[i])) return false;
  }
  if (!macValid(tmp)) return false;
  memcpy(out, tmp, 6U);
  return true;
}

inline bool parseBdAddrBin(const uint8_t *buf, size_t len, uint8_t out[6])
{
  if (!buf || len == 0U || !out) return false;
  // Match linux-zhiyu: strip NUL bytes, trim surrounding ASCII whitespace, accept 17-char XX:XX:.. or 12-char hex.
  uint8_t stripped[32];
  size_t n = 0U;
  for (size_t i = 0U; i < len && n < sizeof(stripped); ++i) {
    if (buf[i] != '\0') stripped[n++] = buf[i];
  }
  size_t start = 0U;
  while (start < n && detail::isSpace(stripped[start])) ++start;
  size_t end = n;
  while (end > start && detail::isSpace(stripped[end - 1U])) --end;
  const size_t tlen = end - start;
  if (tlen == 17U) return parseMac17(stripped + start, out);
  if (tlen == 12U) return parseMac12(stripped + start, out);
  return false;
}

inline bool parseWlanMacBin(const uint8_t *buf, size_t len, uint8_t out[6])
{
  if (!buf || len == 0U || !out) return false;
  static const char kKey[] = "Intf0MacAddress=";
  constexpr size_t kKeyLen = sizeof(kKey) - 1U;

  size_t pos = 0U;
  while (pos < len) {
    while (pos < len && (buf[pos] == '\r' || buf[pos] == '\n' || buf[pos] == '\0')) ++pos;
    size_t lineStart = pos;
    while (pos < len && buf[pos] != '\r' && buf[pos] != '\n' && buf[pos] != '\0') ++pos;
    size_t lineEnd = pos;
    while (lineStart < lineEnd && (buf[lineStart] == ' ' || buf[lineStart] == '\t')) ++lineStart;
    if (lineEnd - lineStart >= kKeyLen && memcmp(buf + lineStart, kKey, kKeyLen) == 0) {
      const uint8_t *val = buf + lineStart + kKeyLen;
      const size_t vlen = lineEnd - (lineStart + kKeyLen);
      if (vlen >= 12U && parseMac12(val, out)) return true;
      if (vlen >= 17U && parseMac17(val, out)) return true;
    }
  }
  return false;
}

inline bool deriveWlanFromBt(const uint8_t bt[6], uint8_t wlan[6])
{
  if (!macValid(bt) || !wlan) return false;
  memcpy(wlan, bt, 6U);
  const uint16_t tail = static_cast<uint16_t>(
      (((static_cast<uint16_t>(bt[4]) << 8) | bt[5]) + 1U) & 0xFFFFU);
  wlan[4] = static_cast<uint8_t>(tail >> 8);
  wlan[5] = static_cast<uint8_t>(tail & 0xFFU);
  return macValid(wlan);
}

inline bool readPersistMacs(uint64_t partBlocks4k, ReadBlockFn read4k, void *ctx,
                            Scratch *scratch, PersistMacResult *out)
{
  if (!out) return false;
  memset(out, 0, sizeof(*out));
  out->status = "uninitialized";

  detail::FsInfo fs = {};
  fs.partBlocks4k = partBlocks4k;
  fs.read4k = read4k;
  fs.ctx = ctx;
  fs.scratch = scratch;

  if (!detail::parseSuperblock(fs, &out->status)) return false;

  uint32_t btIno = 0U;
  static const char *const kBtPath[] = { "bd_addr.bin" };
  if (detail::lookupPath(fs, kBtPath, 1U, &btIno)) {
    size_t btLen = 0U;
    if (detail::readRegularFile(fs, btIno, &btLen) &&
        parseBdAddrBin(fs.scratch->file, btLen, out->btMac)) {
      out->hasBt = true;
    }
  }

  uint32_t wlanIno = 0U;
  static const char *const kWlanPath1[] = { "peach_v2", "wlan_mac.bin" };
  static const char *const kWlanPath2[] = { "wlan_mac.bin" };
  if (detail::lookupPath(fs, kWlanPath1, 2U, &wlanIno) ||
      detail::lookupPath(fs, kWlanPath2, 1U, &wlanIno)) {
    size_t wlanLen = 0U;
    if (detail::readRegularFile(fs, wlanIno, &wlanLen) &&
        parseWlanMacBin(fs.scratch->file, wlanLen, out->wifiMac)) {
      out->hasWifi = true;
      out->wifiFromFile = true;
    }
  }

  if (!out->hasWifi && out->hasBt && deriveWlanFromBt(out->btMac, out->wifiMac)) {
    out->hasWifi = true;
    out->wifiFromFile = false;
  }

  if (out->hasWifi && out->hasBt) {
    out->status = out->wifiFromFile ? "ok-both" : "ok-bt-derived-wifi";
    return true;
  }
  if (out->hasWifi) {
    out->status = "ok-wifi-only";
    return true;
  }
  if (out->hasBt) {
    out->status = "ok-bt-only";
    return true;
  }
  out->status = "no-mac-files";
  return false;
}

}  // namespace zhiyu_persist
