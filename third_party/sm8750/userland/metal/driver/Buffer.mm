// SPDX-License-Identifier: BSD-2-Clause-Patent
#import "Buffer.h"
#import "Heap.h"
#import "Texture.h"

namespace {

constexpr VkBufferUsageFlags everyUsage =
    VK_BUFFER_USAGE_TRANSFER_SRC_BIT | VK_BUFFER_USAGE_TRANSFER_DST_BIT | VK_BUFFER_USAGE_UNIFORM_TEXEL_BUFFER_BIT |
    VK_BUFFER_USAGE_STORAGE_TEXEL_BUFFER_BIT | VK_BUFFER_USAGE_STORAGE_BUFFER_BIT | VK_BUFFER_USAGE_INDEX_BUFFER_BIT |
    VK_BUFFER_USAGE_VERTEX_BUFFER_BIT | VK_BUFFER_USAGE_INDIRECT_BUFFER_BIT | VK_BUFFER_USAGE_SHADER_DEVICE_ADDRESS_BIT;

}  // namespace

@implementation AdrenoBuffer

- (instancetype)initWithDevice:(AdrenoDevice *)device length:(NSUInteger)length options:(MTLResourceOptions)options {
    if (!length || length > device->_gpu->limits.maxBufferBytes) {
        logRefusal([NSString stringWithFormat:@"a buffer of %lu bytes", length]);
        return nil;
    }
    AdrenoMemory *memory = [AdrenoMemory allocate:length
                                        alignment:bufferAlignment
                                          options:options
                                          tracked:isTracked(options)
                                           device:device];
    if (!memory) return nil;
    self = [self initInHeapOf:device memory:memory length:length options:options];
    return [self bindAtOffset:0] ? self : nil;
}

- (instancetype)initWithDevice:(AdrenoDevice *)device
                         bytes:(void *)bytes
                        length:(NSUInteger)length
                       options:(MTLResourceOptions)options
                   deallocator:(void (^)(void *, NSUInteger))deallocator {
    const MTLStorageMode storage = storageMode(options);
    if (!length || (storage != MTLStorageModeShared && storage != MTLStorageModeManaged)) {
        logRefusal([NSString stringWithFormat:@"a buffer over %lu bytes, storage mode %lu", length, storage]);
        return nil;
    }
    AdrenoMemory *memory = [AdrenoMemory importBytes:bytes
                                              length:length
                                             tracked:isTracked(options)
                                         deallocator:deallocator
                                              device:device];
    if (!memory) return nil;
    self = [self initInHeapOf:device memory:memory length:length options:options];
    return [self bindAtOffset:0] ? self : nil;
}

- (instancetype)initWithSurface:(AdrenoMemory *)surface {
    self = [self initInHeapOf:surface->_device
                       memory:surface
                       length:IOSurfaceGetAllocSize(surface->_surface)
                      options:MTLResourceStorageModeShared];
    return [self bindAtOffset:0] ? self : nil;
}

- (instancetype)initInHeapOf:(AdrenoDevice *)device memory:(AdrenoMemory *)memory length:(NSUInteger)length options:(MTLResourceOptions)options {
    if ((self = [super initWithDevice:device memory:memory options:options])) _length = length;
    return self;
}

- (bool)bindAtOffset:(NSUInteger)offset {
    _memoryOffset = _memory->_allocation.offset + offset;
    _address = _memory->_allocation.address + offset;
    const VkBufferCreateInfo info = {
        .sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO,
        .size = _length,
        .usage = everyUsage,
    };
    return vkCreateBuffer(_device->_gpu->handle, &info, nullptr, &_buffer) == VK_SUCCESS &&
           vkBindBufferMemory(_device->_gpu->handle, _buffer, _memory->_allocation.memory, _memoryOffset) == VK_SUCCESS;
}

- (void)dealloc {
    if (_buffer) vkDestroyBuffer(_device->_gpu->handle, _buffer, nullptr);
    [(AdrenoHeap *)_heap vacate:self];
}

- (NSUInteger)length { return _length; }
- (uint64_t)gpuAddress { return _address; }
- (IOSurfaceRef)_aneIOSurface { return self.iosurface; }

- (void *)contents {
    char *contents = static_cast<char *>(_memory->_allocation.contents);
    return contents ? contents + _heapOffset : nullptr;
}

- (void)didModifyRange:(NSRange)range {}               // the CPU and the GPU share the memory

- (id<MTLTexture>)newTextureWithDescriptor:(MTLTextureDescriptor *)descriptor offset:(NSUInteger)offset bytesPerRow:(NSUInteger)bytesPerRow {
    return [[AdrenoTexture alloc] initWithBuffer:self descriptor:descriptor offset:offset bytesPerRow:bytesPerRow];
}
- (id<MTLTexture>)newLinearTextureWithDescriptor:(MTLTextureDescriptor *)descriptor
                                          offset:(NSUInteger)offset
                                     bytesPerRow:(NSUInteger)bytesPerRow
                                   bytesPerImage:(NSUInteger)bytesPerImage {
    return [self newTextureWithDescriptor:descriptor offset:offset bytesPerRow:bytesPerRow];      // of one image
}

- (void)addDebugMarker:(NSString *)marker range:(NSRange)range {}
- (void)removeAllDebugMarkers {}

- (id<MTLBuffer>)newRemoteBufferViewForDevice:(id<MTLDevice>)device { return nil; }      // there is no other device
- (id<MTLBuffer>)remoteStorageBuffer { return nil; }
- (MTLBufferSparseTier)sparseBufferTier { return MTLBufferSparseTierNone; }

REFUSED_OBJECT(newTiledTextureWithDescriptor:(MTLTextureDescriptor *)descriptor offset:(NSUInteger)offset bytesPerRow:(NSUInteger)bytesPerRow)
REFUSED_OBJECT(newTensorWithDescriptor:(id)descriptor offset:(NSUInteger)offset error:(NSError **)error)

@end
