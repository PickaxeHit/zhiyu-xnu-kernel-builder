# SPDX-License-Identifier: BSD-2-Clause-Patent
"""The system disk: Apple's System volume and the Data volume in one APFS container, a volume group as on a Mac.

The disk is what the native block driver serves from the macOS partition. Like a Mac's internal disk it holds a GUID
partition table (512-byte sectors, the driver's block size) with the iBoot system container (Apple_APFS_ISC: the xART and
Hardware volumes that launchd's mount phase looks for in a container of its own) and the main container. The main container
is Apple's OS image, grown in place to fill its partition, with the Data, Preboot and VM volumes added and the Data volume
in a group with Apple's System volume (image/apfs-tools/scripts/apfs-add-volumes.py): of the System volume only its group
UUID changes, as a restore leaves it.

The macOS partition holds the disk as a self-contained store (drivers/common/ramblock/PersistOverlay.h): block 0 the
header, then a presence bitmap with a bit per page of the disk, then page i at block 1 + bitmap blocks + i. A clear bit reads
as a zero page, so an installation writes the header, the bitmap and the pages that hold data, nothing else. It writes them in
two images, as the driver initialises a store: the first clears the header block and writes the bitmap and the pages, the second
writes only the header. An installation stopped before the second leaves no valid header, and the driver opens no store there.
"""
import bisect
import hashlib
import importlib.util
import os
from pathlib import Path
import stat
import struct
import sys
import tempfile
import uuid
import zlib

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from packed_ramdisk import data_ranges, logical_hash  # noqa: E402

PAGE = 4096
SECTOR = 512
MIB = 1 << 20
ISC_BYTES = 1024 * MIB   # mkapfs allows a volume per 512 MiB: room for xART and Hardware
APFS = uuid.UUID('7c3457ef-0000-11aa-aa11-00306543ecac')
APFS_ISC = uuid.UUID('69646961-6700-11aa-aa11-00306543ecac')
# The disk's own GUIDs are derived from these names, so the same inputs give the same bytes.
NAMESPACE = uuid.UUID('6a1b2c3d-4e5f-4061-8a72-93b4c5d6e7f8')
# Store header extension flags (PersistOverlay.h): every page of the disk is in the store, and the store is the system disk.
SELF_CONTAINED, SYSTEM = 1, 4


def store_pages(partition_bytes):
    """The pages of the largest disk whose store fits a partition of this size, in whole MiB."""
    blocks = partition_bytes // PAGE
    pages = blocks - 1 - -(-blocks // (8 * PAGE + 1))
    while 1 + -(-pages // (8 * PAGE)) + pages > blocks:
        pages -= 1
    return pages // (MIB // PAGE) * (MIB // PAGE)


def geometry(logical):
    """(first byte, bytes) of the iBoot system container and of the main container on a disk of LOGICAL bytes."""
    if logical % MIB or logical < 64 * 1024 * MIB:
        raise ValueError('the system disk must be whole MiB and at least 64 GiB')
    isc = (MIB, ISC_BYTES)
    main = (MIB + ISC_BYTES, logical - MIB - ISC_BYTES - MIB)
    return isc, main


def _gpt_name(name):
    return name.encode('utf-16-le').ljust(72, b'\0')


def gpt(logical):
    """The protective MBR and both GPT copies of the disk: [(byte offset, bytes)]."""
    sectors = logical // SECTOR
    isc, main = geometry(logical)
    entries = bytearray(128 * 128)
    for index, (kind, name, (first, size)) in enumerate([(APFS_ISC, 'iBootSystemContainer', isc), (APFS, 'Container', main)]):
        struct.pack_into('<16s16sQQQ72s', entries, 128 * index, kind.bytes_le, uuid.uuid5(NAMESPACE, name).bytes_le,
                         first // SECTOR, (first + size) // SECTOR - 1, 0, _gpt_name(name))
    entries_crc = zlib.crc32(entries)

    def header(current, backup, table):
        block = bytearray(SECTOR)
        struct.pack_into('<8sIIIIQQQQ16sQIII', block, 0, b'EFI PART', 0x10000, 92, 0, 0, current, backup, 34, sectors - 34,
                         uuid.uuid5(NAMESPACE, 'disk').bytes_le, table, 128, 128, entries_crc)
        struct.pack_into('<I', block, 16, zlib.crc32(block[:92]))
        return bytes(block)

    mbr = bytearray(SECTOR)
    struct.pack_into('<8BII', mbr, 446, 0, 0, 2, 0, 0xee, 0xff, 0xff, 0xff, 1, min(sectors - 1, 0xffffffff))
    mbr[510:512] = b'\x55\xaa'
    return [(0, bytes(mbr)), (SECTOR, header(1, sectors - 1, 2)), (2 * SECTOR, bytes(entries)),
            ((sectors - 33) * SECTOR, bytes(entries)), ((sectors - 1) * SECTOR, header(sectors - 1, 1, sectors - 33))]


def size_of(path):
    """The bytes of a file or a block device."""
    with open(path, 'rb') as handle:
        return os.lseek(handle.fileno(), 0, os.SEEK_END)


def copy_into(source, disk, offset):
    """Copy the data regions of SOURCE into DISK at OFFSET; its holes stay holes (on a block device: are not written)."""
    size = Path(source).stat().st_size
    with open(source, 'rb') as src, open(disk, 'r+b') as dst:
        device = stat.S_ISBLK(os.fstat(dst.fileno()).st_mode)
        for start, end in data_ranges(src, size):
            done = start
            while done < end:
                if device:   # copy_file_range copies between regular files only
                    done += os.pwrite(dst.fileno(), os.pread(src.fileno(), min(end - done, 4 * MIB), done), offset + done)
                else:
                    done += os.copy_file_range(src.fileno(), dst.fileno(), end - done, done, offset + done)


def volume_tools(mkapfs=None):
    """macOS-DroidVM's apfs-add-volumes.py, with the pinned mkapfs (which only adding a volume needs)."""
    spec = importlib.util.spec_from_file_location('apfs_add_volumes', HERE / 'apfs-tools/scripts/apfs-add-volumes.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if mkapfs:
        module.MKAPFS = Path(mkapfs)
    return module


def isc_container(tools, mkapfs, path, uuids):
    """The iBoot system container: an xART and a Hardware volume. mkapfs makes the first volume; its role is set in place."""
    with open(path, 'xb') as handle:
        handle.truncate(ISC_BYTES)
    tools.subprocess.run(['unshare', '-r', str(mkapfs), '-L', 'xART', '-u', uuids['xART'], str(path)], check=True,
                         stdout=tools.subprocess.DEVNULL)
    image = tools.Image(path)
    (_, _, block, apsb), = tools.Container(image).volumes()
    struct.pack_into('<H', apsb, tools.APSB_ROLE, tools.ROLES['X'])
    image.put(block, apsb)
    image.map.flush()
    tools.add_volumes(image, [('Hardware', tools.ROLES['H'], False, uuids['Hardware'])])


def assemble(os_image, disk, logical, uuids, mkapfs, container=None, scratch=None):
    """Write the system disk DISK (LOGICAL bytes) from Apple's OS container OS_IMAGE: the partition table, the iBoot system
    container and the main container with its added volumes. UUIDS names the volumes' UUIDs. Returns the volume layout.

    An existing DISK (a block device) is written in place, with OS_IMAGE None when Apple's container is already at the main
    container's place; CONTAINER then is the bytes the main container grows to now, the rest of the disk not written until
    finish() grows it to its partition. SCRATCH: a directory for the iBoot system container while it is made."""
    isc, main = geometry(logical)
    tools = volume_tools(mkapfs)
    if not Path(disk).exists():
        with open(disk, 'xb') as handle:
            handle.truncate(logical)
    end = main[0] + (container or main[1])
    with open(disk, 'r+b') as handle:
        for offset, data in gpt(logical):
            if offset < end:
                handle.seek(offset)
                handle.write(data)
    with tempfile.TemporaryDirectory(dir=scratch or Path(disk).parent) as folder:
        isc_path = Path(folder) / 'isc.img'
        isc_container(tools, mkapfs, isc_path, uuids)
        copy_into(isc_path, disk, isc[0])
    if os_image:
        copy_into(os_image, disk, main[0])
    image = tools.Image(disk, main[0], container or main[1])
    tools.add_volumes(image, [('Data', tools.ROLES['D'], False, uuids['Data']),
                              ('Preboot', tools.ROLES['B'], False, uuids['Preboot']),
                              ('VM', tools.ROLES['V'], False, uuids['VM'])], grow_to=container or main[1], group_with=0)
    image.map.flush()
    image.handle.close()
    return volumes(disk, mkapfs)


def gpt_pages(logical, start):
    """{page: its bytes} of the whole pages holding the partition table's parts from byte START on (zeros around them)."""
    pages = {}
    for offset, data in gpt(logical):
        if offset >= start:
            for at in range(offset, offset + len(data), SECTOR):
                pages.setdefault(at // PAGE, bytearray(PAGE))[at % PAGE:at % PAGE + SECTOR] = data[at - offset:at - offset + SECTOR]
    return pages


def finish(disk, mkapfs):
    """Grow the main container of a disk assemble() laid out smaller to its whole partition and write the end of the partition
    table. Returns the pages it wrote, each written whole."""
    logical = size_of(disk)
    _, main = geometry(logical)
    tools = volume_tools(mkapfs)
    image = tools.Image(disk, main[0], main[1])
    tools.grow.grow_container(image, main[1] // PAGE)
    image.map.flush()
    image.handle.close()
    written = {main[0] // PAGE + block for block in image.changed}
    pages = gpt_pages(logical, main[0] + main[1])
    with open(disk, 'r+b') as handle:
        for page, data in pages.items():
            os.pwrite(handle.fileno(), data, page * PAGE)
        os.fsync(handle.fileno())
    return written | set(pages)


def volumes(disk, mkapfs):
    """For each container of the disk, its window and its volumes: index (the Linux driver's vol=), name, role, UUID, group
    UUID and feature flags, read from the latest checkpoint."""
    tools = volume_tools(mkapfs)
    logical = size_of(disk)
    result = {}
    for name, (offset, size) in zip(('isc', 'main'), geometry(logical)):
        image = tools.Image(disk, offset, size)
        entries = []
        for index, _, _, apsb in tools.Container(image).volumes():
            role, = struct.unpack_from('<H', apsb, tools.APSB_ROLE)
            entries.append(dict(
                index=index, name=bytes(apsb[tools.APSB_NAME:tools.APSB_NAME + 256]).split(b'\0')[0].decode(), role=role,
                uuid=str(uuid.UUID(bytes=bytes(apsb[tools.APSB_UUID:tools.APSB_UUID + 16]))).upper(),
                group=str(uuid.UUID(bytes=bytes(apsb[tools.APSB_GROUP:tools.APSB_GROUP + 16]))).upper(),
                features=tools.u64(apsb, tools.APSB_FEATURES)))
        image.handle.close()
        result[name] = dict(offset=offset, size=size, volumes=entries)
    return result


def _crc(data):
    return zlib.crc32(bytes(data))


def store_header(pages, present):
    """The store's block 0: a version 1 header for the empty seed of this size, generation 1, with the extension saying the
    store is self-contained and is the system disk."""
    block = bytearray(PAGE)
    struct.pack_into('<8sIIQ32sI', block, 0, b'SHNGDATA', 1, 64, pages, bytes.fromhex(logical_hash(pages * PAGE, [])), 1)
    struct.pack_into('<I', block, 60, _crc(block[:60]))
    struct.pack_into('<8sIIQ', block, 64, b'SHNGEXT1', SELF_CONTAINED | SYSTEM, 0, present)
    struct.pack_into('<I', block, 124, _crc(block[:60] + block[64:124]))
    return bytes(block)


def empty_seed(path, logical):
    """The packed RAM disk the boot bundle carries for the system disk: its size and no pages (the store holds every page)."""
    Path(path).write_bytes(struct.pack('<8sIIQQ', b'DBRDISK1', 1, PAGE, logical, 0))


SPARSE_MAGIC, RAW, DONT_CARE = 0xED26FF3A, 0xCAC1, 0xCAC3
RUN = 1024   # pages per RAW chunk (4 MiB)


def store_image(disk, destination, partition_bytes):
    """The Android sparse image that installs the store of DISK on a partition of PARTITION_BYTES, all but its header: a zero
    header block, the whole bitmap (its clear bits too, over whatever the partition held), and each page that holds data; the
    rest is left as it is. store_header_image writes the header after it. Returns (pages, present pages, SHA-256 of the store's
    header and bitmap)."""
    logical = Path(disk).stat().st_size
    pages = logical // PAGE
    bitmap_blocks = -(-pages // (8 * PAGE))
    blocks = partition_bytes // PAGE
    if logical % MIB or 1 + bitmap_blocks + pages > blocks:
        raise ValueError(f'a disk of {logical} bytes does not fit a store on {partition_bytes} bytes')
    zero = bytes(PAGE)
    bitmap = bytearray(bitmap_blocks * PAGE)
    chunks = 0
    first_page = 1 + bitmap_blocks
    with open(disk, 'rb') as src, open(destination, 'xb') as out:
        out.write(bytes(28))
        out.write(struct.pack('<HHII', RAW, 0, 1 + bitmap_blocks, 12 + (1 + bitmap_blocks) * PAGE))
        meta_at = out.tell()
        out.write(bytes((1 + bitmap_blocks) * PAGE))
        chunks += 1
        cursor = first_page   # the next partition block the image describes
        present = 0

        def skip_to(block):
            nonlocal chunks, cursor
            if block > cursor:
                out.write(struct.pack('<HHII', DONT_CARE, 0, block - cursor, 12))
                chunks += 1
                cursor = block

        def raw(index, run):
            nonlocal chunks, cursor, present
            skip_to(first_page + index)
            out.write(struct.pack('<HHII', RAW, 0, len(run), 12 + len(run) * PAGE))
            out.write(b''.join(run))
            chunks += 1
            cursor += len(run)
            present += len(run)
            for i in range(index, index + len(run)):
                bitmap[i >> 3] |= 1 << (i & 7)

        for start, end in data_ranges(src, logical):
            # Each range starts in a page after the last one written (the data ranges of a file on a 4 KiB block filesystem).
            if first_page + start // PAGE < cursor:
                raise ValueError(f'{disk}: data at byte {start} shares a page with the data before it')
            src.seek(start // PAGE * PAGE)
            index = start // PAGE
            run, run_start = [], None
            while index * PAGE < end:
                data = src.read(min(RUN * PAGE, -(-end // PAGE) * PAGE - index * PAGE))
                for at in range(0, len(data), PAGE):
                    page = data[at:at + PAGE]
                    if page != zero:
                        if run and (run_start + len(run) != index or len(run) == RUN):
                            raw(run_start, run)
                            run = []
                        if not run:
                            run_start = index
                        run.append(page)
                    index += 1
            if run:
                raw(run_start, run)
        skip_to(blocks)
        out.seek(meta_at + PAGE)
        out.write(bitmap)
        out.seek(0)
        out.write(struct.pack('<IHHHHIIII', SPARSE_MAGIC, 1, 0, 28, 12, PAGE, blocks, chunks, 0))
    return pages, present, hashlib.sha256(store_header(pages, present) + bytes(bitmap)).hexdigest()


def store_header_image(destination, partition_bytes, pages, present):
    """The Android sparse image written after store_image's: the store's header in block 0 and nothing else. It describes the
    whole partition (the rest DONT_CARE): given a shorter image, the bootloader writes zeros over the rest of the partition."""
    blocks = partition_bytes // PAGE
    if blocks < 2:
        raise ValueError(f'a partition of {partition_bytes} bytes holds no store')
    with open(destination, 'xb') as out:
        out.write(struct.pack('<IHHHHIIII', SPARSE_MAGIC, 1, 0, 28, 12, PAGE, blocks, 2, 0))
        out.write(struct.pack('<HHII', RAW, 0, 1, 12 + PAGE) + store_header(pages, present))
        out.write(struct.pack('<HHII', DONT_CARE, 0, blocks - 1, 12))


def bitmap_blocks(pages):
    return -(-pages // (8 * PAGE))


def main_window():
    """The first page of the main container on the disk (geometry: after the partition table's MiB and the iBoot system
    container)."""
    return (MIB + ISC_BYTES) // PAGE


class Store:
    """An installed store, read through READ(partition blocks) -> {block: bytes}: its header, its bitmap and so the disk's
    pages, of which a clear bit reads as zero (PersistOverlay.h). PAGES: the disk's pages; another size, or a store that is not a
    self-contained system disk, is refused."""

    def __init__(self, read, pages):
        self.read_blocks, self.pages = read, pages
        header = read([0])[0]
        magic, version, size, stored = struct.unpack_from('<8sIIQ', header)
        flags, = struct.unpack_from('<I', header, 72)
        if (magic, version, size) != (b'SHNGDATA', 1, 64) or header[64:72] != b'SHNGEXT1' or \
                struct.unpack_from('<I', header, 124)[0] != _crc(header[:60] + header[64:124]):
            raise ValueError('the macos partition holds no installed system disk')
        if stored != pages or flags & (SELF_CONTAINED | SYSTEM) != SELF_CONTAINED | SYSTEM:
            raise ValueError(f'the installed system disk has {stored} pages (flags {flags:#x}), this one {pages}: install anew')
        blocks = read(range(1, 1 + bitmap_blocks(pages)))
        self.bitmap = bytearray(b''.join(blocks[b] for b in range(1, 1 + bitmap_blocks(pages))))

    def has(self, page):
        return self.bitmap[page >> 3] >> (page & 7) & 1

    def block(self, page):
        """The partition block that holds page PAGE of the disk."""
        return 1 + bitmap_blocks(self.pages) + page

    def window(self, first):
        """The blocks of the container whose block 0 is page FIRST of the disk."""
        store = self

        class Window:
            def read(self, numbers):
                present = {n: store.block(first + n) for n in numbers if store.has(first + n)}
                data = store.read_blocks(sorted(set(present.values()))) if present else {}
                return {n: data[present[n]] if n in present else bytes(PAGE) for n in numbers}
        return Window()


class StoreImage:
    """The system disk held by an installation's store image (store_image) of a disk of PAGES pages: page i of the disk at
    partition block 1 + bitmap blocks + i; a page the image does not hold is zero."""

    def __init__(self, path, pages):
        self.base = 1 + bitmap_blocks(pages)
        self.handle = open(path, 'rb')
        magic, major, _, file_header, chunk_header, block, total, count, _ = struct.unpack('<IHHHHIIII', self.handle.read(28))
        if (magic, major, file_header, chunk_header, block) != (SPARSE_MAGIC, 1, 28, 12, PAGE):
            raise ValueError(f'{path}: not a store image')
        self.starts, self.chunks = [], []   # each RAW chunk: its first partition block; its blocks and file offset
        cursor, offset = 0, 28
        for _ in range(count):
            kind, _, blocks, size = struct.unpack('<HHII', self.handle.read(12))
            if kind == RAW:
                self.starts.append(cursor)
                self.chunks.append((blocks, offset + 12))
            elif kind != DONT_CARE:
                raise ValueError(f'{path}: chunk type {kind:#x} in a store image')
            offset += size
            self.handle.seek(offset)
            cursor += blocks

    def pages(self, page, count):
        """COUNT pages of the disk from page PAGE."""
        out = bytearray()
        block, end = self.base + page, self.base + page + count
        while block < end:
            i = bisect.bisect_right(self.starts, block) - 1
            if i >= 0 and block < self.starts[i] + self.chunks[i][0]:
                blocks, offset = self.chunks[i]
                n = min(end, self.starts[i] + blocks) - block
                self.handle.seek(offset + (block - self.starts[i]) * PAGE)
                out += self.handle.read(n * PAGE)
            else:
                n = min(end, self.starts[i + 1] if i + 1 < len(self.starts) else end) - block
                out += bytes(n * PAGE)
            block += n
        return bytes(out)

    def window(self, first):
        """The blocks of the container whose block 0 is page FIRST of the disk: read() by the batch, data() by the run."""
        image = self

        class Window:
            def read(self, numbers):
                return {n: image.pages(first + n, 1) for n in numbers}

            def data(self, start, count):
                return image.pages(first + start, count)
        return Window()


class SparseWriter:
    """An Android sparse image of a partition of BLOCKS blocks, written block by block in increasing order: RAW chunks of up to
    RUN blocks, DONT_CARE between and after them (the partition keeps what it holds there)."""

    def __init__(self, path, blocks):
        self.out, self.blocks = open(path, 'xb'), blocks
        self.out.write(bytes(28))
        self.cursor, self.chunks, self.run, self.run_start, self.written = 0, 0, [], None, 0

    def _flush(self):
        if self.run:
            if self.run_start > self.cursor:
                self.out.write(struct.pack('<HHII', DONT_CARE, 0, self.run_start - self.cursor, 12))
                self.chunks += 1
            self.out.write(struct.pack('<HHII', RAW, 0, len(self.run), 12 + len(self.run) * PAGE))
            self.out.write(b''.join(self.run))
            self.chunks += 1
            self.cursor = self.run_start + len(self.run)
            self.written += len(self.run)
            self.run = []

    def put(self, block, data):
        if block < (self.run_start or 0) + len(self.run) or block >= self.blocks:
            raise ValueError(f'block {block} out of order in a sparse image')
        if self.run and (self.run_start + len(self.run) != block or len(self.run) == RUN):
            self._flush()
        if not self.run:
            self.run_start = block
        self.run.append(bytes(data))

    def close(self):
        self._flush()
        if self.cursor < self.blocks:
            self.out.write(struct.pack('<HHII', DONT_CARE, 0, self.blocks - self.cursor, 12))
            self.chunks += 1
        self.out.seek(0)
        self.out.write(struct.pack('<IHHHHIIII', SPARSE_MAGIC, 1, 0, 28, 12, PAGE, self.blocks, self.chunks, 0))
        self.out.close()
        return self.written


# The images update_images writes, in the order they are written.
UPDATE_IMAGES = ('pages.sparse', 'bitmap.sparse', 'commit.sparse', 'copy.sparse')


def update_images(store, first, writes, copies, commit, partition_bytes, destination):
    """The images that write a committed transaction of the container at page FIRST of the disk into STORE (Store) on a
    partition of PARTITION_BYTES, each in DESTINATION, in the store's order (PersistOverlay.h: a bit never names a page not yet
    written): pages.sparse every page the transaction writes, bitmap.sparse then the bitmap blocks that mark them present,
    commit.sparse the checkpoint superblock, which commits the transaction, and copy.sparse block 0's copy of it. Every page
    pages.sparse writes is free in the container, which stays as it was until commit.sparse is written. WRITES, COMMIT:
    {container block: data}; COPIES: [(source, start, target, count)]. Returns (bitmap blocks, pages, check): CHECK is the
    partition blocks of the metadata pages and bitmap blocks written before the commit, and the SHA-256 of their contents in
    block order, to read back before committing."""
    blocks = partition_bytes // PAGE
    destination = Path(destination)
    before = bytes(store.bitmap)
    # a commit page not yet in the store is written as zeros first: what the partition holds there is no superblock of ours
    metadata = {**writes, **{b: bytes(PAGE) for b in commit if not store.has(first + b)}}
    segments = sorted([(b, 1, None, d) for b, d in metadata.items()] + [(t, n, s, start) for s, start, t, n in copies],
                      key=lambda segment: segment[0])
    image = SparseWriter(destination / UPDATE_IMAGES[0], blocks)
    for target, count, source, data in segments:
        for page in range(first + target, first + target + count):
            store.bitmap[page >> 3] |= 1 << (page & 7)
        if source is None:
            image.put(store.block(first + target), data)
            continue
        for at in range(0, count, RUN):
            n = min(RUN, count - at)
            chunk = source.data(data + at, n)
            for k in range(n):
                image.put(store.block(first + target + at + k), chunk[k * PAGE:(k + 1) * PAGE])
    pages = image.close()
    changed = {1 + i: bytes(store.bitmap[i * PAGE:(i + 1) * PAGE]) for i in range(len(before) // PAGE)
               if before[i * PAGE:(i + 1) * PAGE] != store.bitmap[i * PAGE:(i + 1) * PAGE]}
    image = SparseWriter(destination / UPDATE_IMAGES[1], blocks)
    for block, data in sorted(changed.items()):
        image.put(block, data)
    image.close()
    for name, group in zip(UPDATE_IMAGES[2:], ([b for b in commit if b], [b for b in commit if not b])):
        image = SparseWriter(destination / name, blocks)
        for b in group:
            image.put(store.block(first + b), commit[b])
        image.close()
    check = {**changed, **{store.block(first + b): data for b, data in metadata.items()}}
    digest = hashlib.sha256(b''.join(check[block] for block in sorted(check))).hexdigest()
    return len(changed), pages, (sorted(check), digest)


# The volumes a system update replaces, by their slot in the main container (build_volumes.VOLUME): the System and Preboot
# volumes. The Data and VM volumes, and any volume macOS added (its Update volume), stay as they are.
SYSTEM_SLOTS = {0: 0x1, 2: 0x10}


def volumes_of(txn, tools):
    """{slot: (role, UUID text, incompatible features)} of the volumes of a container's latest checkpoint."""
    result = {}
    for index, _, _, apsb in txn.volumes():
        role, = struct.unpack_from('<H', apsb, tools.APSB_ROLE)
        result[index] = (role, str(uuid.UUID(bytes=bytes(apsb[tools.APSB_UUID:tools.APSB_UUID + 16]))).upper(),
                         tools.u64(apsb, tools.APSB_INCOMPAT))
    return result


class SystemUpdate:
    """The installed system disk, read from its store on the macos partition through READ(partition blocks) -> {block: bytes},
    and the system disk of a bundle's store image IMAGE (None for a bundle that carries none), both of PAGES pages. The layout
    is checked on the disks themselves: the store's size and kind, the main container's size, and the volumes the update keeps
    (Data, VM) the same volumes, in the same slots, of the same format; the System and Preboot volumes where it puts them."""

    def __init__(self, read, pages, image=None):
        try:
            self._open(read, pages, image)
        except SystemExit as refusal:   # what apfs-add-volumes.py refuses is a refusal of this update
            raise ValueError(f'{refusal}; nothing was written') from None

    def _open(self, read, pages, image):
        self.tools = volume_tools()
        self.store = Store(read, pages)
        self.first = main_window()
        self.live = self.store.window(self.first)
        installed = self.tools.Transaction(self.live)
        self.installed = volumes_of(installed, self.tools)
        # apfs_modified_by: the programs that last wrote each volume, newest first
        self.writers = {index: [bytes(apsb[at:at + 32]).split(b'\0')[0].decode(errors='replace') for at in range(320, 704, 48)
                                if apsb[at]] for index, _, _, apsb in installed.volumes()}
        self.new = self.image = None
        if any(self.installed.get(slot, (None,))[0] != role for slot, role in SYSTEM_SLOTS.items()):
            raise ValueError(f'the installed system disk has no System and Preboot volume in slots {sorted(SYSTEM_SLOTS)}: '
                             'install anew')
        if image:
            self.image = StoreImage(image, pages).window(self.first)
            new = self.tools.Transaction(self.image)
            self.new = volumes_of(new, self.tools)
            kept = [slot for slot in self.new if slot not in SYSTEM_SLOTS]
            blocks = [self.tools.u64(t.sb, 40) for t in (installed, new)]
            if blocks[0] != blocks[1] or any(self.installed.get(s) != self.new[s] for s in kept):
                raise ValueError(f'the installed system disk is laid out otherwise than this one (container blocks {blocks}, '
                                 f'volumes {self.installed} and {self.new}): install anew')

    def system(self, volumes):
        return {slot: volumes[slot][1] for slot in SYSTEM_SLOTS}

    def differs(self):
        """The bundle's System and Preboot volumes are not the installed ones (by their UUIDs: Apple's System volume has its own
        for each macOS build)."""
        return self.new is not None and self.system(self.installed) != self.system(self.new)

    def replace(self, partition_bytes):
        """Put the bundle's System and Preboot volumes in place of the installed ones; the rest of the disk stays (the Data volume
        and its blocks, the other volumes, the partition table, the iBoot system container). Returns what it frees and writes,
        and write(DESTINATION), which writes the images there (update_images) for a partition of PARTITION_BYTES."""
        try:
            sources = {}
            for index, _, block, apsb in self.tools.Transaction(self.image).volumes():
                if index in SYSTEM_SLOTS:
                    sources[index] = self.tools.Volume(self.image, block, apsb, files=True)
            txn = self.tools.replace_volumes(self.live, sources)
            writes, commit = txn.commit()
        except SystemExit as refusal:
            raise ValueError(f'{refusal}; nothing was written') from None
        result = dict(installed=self.system(self.installed), new=self.system(self.new), xid=(txn.old_xid, txn.xid),
                      preboot_writers=self.writers[2],
                      metadata_blocks=len(writes), data_blocks=sum(count for _, _, _, count in txn.copies),
                      freed_blocks=sum(count for _, count in txn.freed))

        def write(destination):
            result['bitmap_blocks'], result['pages'], result['check'] = update_images(
                self.store, self.first, writes, txn.copies, commit, partition_bytes, destination)
            return result
        return result, write
