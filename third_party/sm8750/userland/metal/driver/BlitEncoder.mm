// SPDX-License-Identifier: BSD-2-Clause-Patent
#import "BlitEncoder.h"
#import "Buffer.h"
#import "Events.h"
#import "IndirectCommands.h"
#import "RenderEncoder.h"
#import "Texture.h"

#include <algorithm>

namespace {

VkOffset3D offset(MTLOrigin origin) { return {int32_t(origin.x), int32_t(origin.y), int32_t(origin.z)}; }
VkExtent3D extent(MTLSize size) { return {uint32_t(size.width), uint32_t(size.height), uint32_t(size.depth)}; }

// Whether texels can be moved in and out as they are.
bool isPlain(AdrenoTexture *texture) { return texture->_image && texture->_format == format::info(texture->_shape.pixelFormat).format; }

// The part of a texture that a copy with OPTIONS moves, and the bytes of its texels or blocks.
struct Part {
    VkImageAspectFlags aspects;
    NSUInteger bytes;                                  // zero: they have no layout a buffer could hold
};
Part partOf(AdrenoTexture *texture, MTLBlitOption options) {
    const VkImageAspectFlags all = texture->_aspects;
    if (all == (VK_IMAGE_ASPECT_DEPTH_BIT | VK_IMAGE_ASPECT_STENCIL_BIT)) {
        if (options & MTLBlitOptionDepthFromDepthStencil) return {VK_IMAGE_ASPECT_DEPTH_BIT, sizeof(float)};
        if (options & MTLBlitOptionStencilFromDepthStencil) return {VK_IMAGE_ASPECT_STENCIL_BIT, 1};
        return {all, 0};
    }
    return {all, format::info(texture->_shape.pixelFormat).blockBytes};
}

}  // namespace

@implementation AdrenoBlitEncoder {
    AdrenoCommandBuffer *__unsafe_unretained _owner;
    VkCommandBuffer _commands;
    Copies _copies;                                    // up to date
}

- (instancetype)initWithCommandBuffer:(AdrenoCommandBuffer *)commandBuffer {
    if (!(self = [super initWithCommandBuffer:commandBuffer])) return nil;
    _owner = commandBuffer;
    _commands = commandBuffer.commands;
    _owner->_hazards.beginEncoder();
    return self;
}

- (void)refuse:(SEL)method { [_owner fail:NSStringFromSelector(method)]; }
- (NSUInteger)getType { return 2; }                    // blit, as the base class numbers its encoders

- (void)refresh:(AdrenoResource *)resource written:(bool)written __attribute__((objc_direct)) {
    if (![resource isKindOfClass:AdrenoTexture.class] || !((AdrenoTexture *)resource)->_copied) return;
    if (_copies.add((AdrenoTexture *)resource, written)) [(AdrenoTexture *)resource refreshIn:_commands after:_owner->_hazards];
}

- (void)endEncoding {
    _copies.writeBack(_commands, _owner->_hazards);
    [super endEncoding];
}

// Puts a copy from SOURCE to DESTINATION after everything it depends on.
- (void)orderFrom:(AdrenoResource *)source to:(AdrenoResource *)destination __attribute__((objc_direct)) {
    Hazards &hazards = _owner->_hazards;
    [self refresh:source written:false];
    [self refresh:destination written:true];
    hazards.beginScope();
    if (source) {
        _owner->_upkeep.retain(source);
        hazards.access(source->_memory, bit(UnitTransfer), 0);
    }
    if (destination) {
        _owner->_upkeep.retain(destination);
        hazards.access(destination->_memory, 0, bit(UnitTransfer));
    }
    record(_commands, hazards.take());
}

// ---- buffers

- (void)copyFromBuffer:(id<MTLBuffer>)sourceBuffer
          sourceOffset:(NSUInteger)sourceOffset
              toBuffer:(id<MTLBuffer>)destinationBuffer
     destinationOffset:(NSUInteger)destinationOffset
                  size:(NSUInteger)size {
    AdrenoBuffer *source = (AdrenoBuffer *)sourceBuffer, *destination = (AdrenoBuffer *)destinationBuffer;
    if (!size) return;
    [self orderFrom:source to:destination];
    const VkBufferCopy region = {sourceOffset, destinationOffset, size};
    vkCmdCopyBuffer(_commands, source->_buffer, destination->_buffer, 1, &region);
}

// Writes copies of PATTERN, of which vkCmdFillBuffer does the whole words.
- (void)fill:(AdrenoBuffer *)buffer range:(NSRange)range pattern:(uint32_t)pattern __attribute__((objc_direct)) {
    if (!range.length) return;
    [self orderFrom:nil to:buffer];
    const NSUInteger begin = range.location, end = NSMaxRange(range);
    const NSUInteger firstWord = std::min((begin + 3) & ~NSUInteger(3), end), lastWord = std::max(end & ~NSUInteger(3), firstWord);
    if (lastWord > firstWord) vkCmdFillBuffer(_commands, buffer->_buffer, firstWord, lastWord - firstWord, pattern);
    for (const auto &[from, to] : {std::pair(begin, firstWord), std::pair(lastWord, end)}) {
        if (from == to) continue;
        const Slice bytes = _owner->_upkeep.copy(&pattern, sizeof pattern);
        const VkBufferCopy region = {bytes.offset, from, to - from};
        vkCmdCopyBuffer(_commands, bytes.buffer, buffer->_buffer, 1, &region);
    }
}
- (void)fillBuffer:(id<MTLBuffer>)buffer range:(NSRange)range value:(uint8_t)value {
    [self fill:(AdrenoBuffer *)buffer range:range pattern:value * 0x01010101u];
}
- (void)fillBuffer:(id<MTLBuffer>)buffer range:(NSRange)range pattern4:(uint32_t)pattern {
    if (range.location % 4 || range.length % 4) return [self refuse:_cmd];
    [self fill:(AdrenoBuffer *)buffer range:range pattern:pattern];
}

// ---- between buffers and textures

// Describes the copy; false when the buffer's side has no such layout.
- (bool)region:(VkBufferImageCopy *)region
            of:(AdrenoTexture *)texture
         slice:(NSUInteger)slice
         level:(NSUInteger)level
        origin:(MTLOrigin)origin
          size:(MTLSize)size
        offset:(NSUInteger)bufferOffset
   bytesPerRow:(NSUInteger)bytesPerRow
 bytesPerImage:(NSUInteger)bytesPerImage
       options:(MTLBlitOption)options __attribute__((objc_direct)) {
    const Part part = partOf(texture, options);
    const format::Info &info = format::info(texture->_shape.pixelFormat);
    if (size.depth == 1) bytesPerImage = 0;            // which clients then give any value
    if (!part.bytes || bytesPerRow % part.bytes || (bytesPerRow && bytesPerImage % bytesPerRow)) return false;
    VkImageSubresourceLayers layers = [texture layersOfLevel:level slice:slice count:1];
    layers.aspectMask = part.aspects;
    *region = {
        .bufferOffset = bufferOffset,
        .bufferRowLength = uint32_t(bytesPerRow / part.bytes * info.blockWidth),
        .bufferImageHeight = bytesPerRow ? uint32_t(bytesPerImage / bytesPerRow * info.blockHeight) : 0,
        .imageSubresource = layers,
        .imageOffset = offset(origin),
        .imageExtent = extent(size),
    };
    return true;
}

- (void)copyFromBuffer:(id<MTLBuffer>)sourceBuffer
           sourceOffset:(NSUInteger)sourceOffset
      sourceBytesPerRow:(NSUInteger)bytesPerRow
    sourceBytesPerImage:(NSUInteger)bytesPerImage
             sourceSize:(MTLSize)size
              toTexture:(id<MTLTexture>)texture
       destinationSlice:(NSUInteger)slice
       destinationLevel:(NSUInteger)level
      destinationOrigin:(MTLOrigin)origin
                options:(MTLBlitOption)options {
    AdrenoBuffer *source = (AdrenoBuffer *)sourceBuffer;
    AdrenoTexture *destination = (AdrenoTexture *)texture;
    VkBufferImageCopy region;
    if (!isPlain(destination) ||
        ![self region:&region of:destination slice:slice level:level origin:origin size:size offset:sourceOffset bytesPerRow:bytesPerRow
              bytesPerImage:bytesPerImage options:options])
        return [self refuse:_cmd];
    [self orderFrom:source to:destination];
    vkCmdCopyBufferToImage(_commands, source->_buffer, destination->_image, VK_IMAGE_LAYOUT_GENERAL, 1, &region);
}
- (void)copyFromBuffer:(id<MTLBuffer>)source
           sourceOffset:(NSUInteger)sourceOffset
      sourceBytesPerRow:(NSUInteger)bytesPerRow
    sourceBytesPerImage:(NSUInteger)bytesPerImage
             sourceSize:(MTLSize)size
              toTexture:(id<MTLTexture>)texture
       destinationSlice:(NSUInteger)slice
       destinationLevel:(NSUInteger)level
      destinationOrigin:(MTLOrigin)origin {
    [self copyFromBuffer:source sourceOffset:sourceOffset sourceBytesPerRow:bytesPerRow sourceBytesPerImage:bytesPerImage sourceSize:size
               toTexture:texture destinationSlice:slice destinationLevel:level destinationOrigin:origin options:MTLBlitOptionNone];
}

- (void)copyFromTexture:(id<MTLTexture>)texture
                 sourceSlice:(NSUInteger)slice
                 sourceLevel:(NSUInteger)level
                sourceOrigin:(MTLOrigin)origin
                  sourceSize:(MTLSize)size
                    toBuffer:(id<MTLBuffer>)buffer
           destinationOffset:(NSUInteger)destinationOffset
      destinationBytesPerRow:(NSUInteger)bytesPerRow
    destinationBytesPerImage:(NSUInteger)bytesPerImage
                     options:(MTLBlitOption)options {
    AdrenoTexture *source = (AdrenoTexture *)texture;
    AdrenoBuffer *destination = (AdrenoBuffer *)buffer;
    VkBufferImageCopy region;
    if (!isPlain(source) ||
        ![self region:&region of:source slice:slice level:level origin:origin size:size offset:destinationOffset bytesPerRow:bytesPerRow
              bytesPerImage:bytesPerImage options:options])
        return [self refuse:_cmd];
    [self orderFrom:source to:destination];
    vkCmdCopyImageToBuffer(_commands, source->_image, VK_IMAGE_LAYOUT_GENERAL, destination->_buffer, 1, &region);
}
- (void)copyFromTexture:(id<MTLTexture>)texture
                 sourceSlice:(NSUInteger)slice
                 sourceLevel:(NSUInteger)level
                sourceOrigin:(MTLOrigin)origin
                  sourceSize:(MTLSize)size
                    toBuffer:(id<MTLBuffer>)buffer
           destinationOffset:(NSUInteger)offset
      destinationBytesPerRow:(NSUInteger)bytesPerRow
    destinationBytesPerImage:(NSUInteger)bytesPerImage {
    [self copyFromTexture:texture sourceSlice:slice sourceLevel:level sourceOrigin:origin sourceSize:size toBuffer:buffer
        destinationOffset:offset destinationBytesPerRow:bytesPerRow destinationBytesPerImage:bytesPerImage options:MTLBlitOptionNone];
}

// ---- between textures

- (void)copy:(AdrenoTexture *)source to:(AdrenoTexture *)destination regions:(const std::vector<VkImageCopy> &)regions __attribute__((objc_direct)) {
    [self orderFrom:source to:destination];
    vkCmdCopyImage(_commands, source->_image, VK_IMAGE_LAYOUT_GENERAL, destination->_image, VK_IMAGE_LAYOUT_GENERAL, uint32_t(regions.size()),
                   regions.data());
}

- (void)copyFromTexture:(id<MTLTexture>)sourceTexture
              sourceSlice:(NSUInteger)sourceSlice
              sourceLevel:(NSUInteger)sourceLevel
             sourceOrigin:(MTLOrigin)sourceOrigin
               sourceSize:(MTLSize)size
                toTexture:(id<MTLTexture>)destinationTexture
         destinationSlice:(NSUInteger)destinationSlice
         destinationLevel:(NSUInteger)destinationLevel
        destinationOrigin:(MTLOrigin)destinationOrigin {
    AdrenoTexture *source = (AdrenoTexture *)sourceTexture, *destination = (AdrenoTexture *)destinationTexture;
    if (!isPlain(source) || !isPlain(destination)) return [self refuse:_cmd];
    const VkImageCopy region = {
        [source layersOfLevel:sourceLevel slice:sourceSlice count:1], offset(sourceOrigin),
        [destination layersOfLevel:destinationLevel slice:destinationSlice count:1], offset(destinationOrigin), extent(size),
    };
    [self copy:source to:destination regions:{region}];
}
- (void)copyFromTexture:(id<MTLTexture>)source
              sourceSlice:(NSUInteger)sourceSlice
              sourceLevel:(NSUInteger)sourceLevel
             sourceOrigin:(MTLOrigin)sourceOrigin
               sourceSize:(MTLSize)size
                toTexture:(id<MTLTexture>)destination
         destinationSlice:(NSUInteger)destinationSlice
         destinationLevel:(NSUInteger)destinationLevel
        destinationOrigin:(MTLOrigin)destinationOrigin
                  options:(MTLBlitOption)options {
    if (options != MTLBlitOptionNone) return [self refuse:_cmd];
    [self copyFromTexture:source sourceSlice:sourceSlice sourceLevel:sourceLevel sourceOrigin:sourceOrigin sourceSize:size
                toTexture:destination destinationSlice:destinationSlice destinationLevel:destinationLevel destinationOrigin:destinationOrigin];
}
- (void)copyFromTexture:(id<MTLTexture>)sourceTexture
            sourceSlice:(NSUInteger)sourceSlice
            sourceLevel:(NSUInteger)sourceLevel
              toTexture:(id<MTLTexture>)destinationTexture
       destinationSlice:(NSUInteger)destinationSlice
       destinationLevel:(NSUInteger)destinationLevel
             sliceCount:(NSUInteger)slices
             levelCount:(NSUInteger)levels {
    AdrenoTexture *source = (AdrenoTexture *)sourceTexture, *destination = (AdrenoTexture *)destinationTexture;
    if (!isPlain(source) || !isPlain(destination)) return [self refuse:_cmd];
    std::vector<VkImageCopy> regions;
    for (NSUInteger i = 0; i < levels; i++)
        regions.push_back({
            [source layersOfLevel:sourceLevel + i slice:sourceSlice count:slices], {0, 0, 0},
            [destination layersOfLevel:destinationLevel + i slice:destinationSlice count:slices], {0, 0, 0},
            extent(source->_shape.sizeOfLevel(sourceLevel + i)),
        });
    [self copy:source to:destination regions:regions];
}
// Copies as many levels as the two have in common, from the first that has the size of the other's first.
- (void)copyFromTexture:(id<MTLTexture>)source toTexture:(id<MTLTexture>)destination {
    const TextureShape &from = ((AdrenoTexture *)source)->_shape, &to = ((AdrenoTexture *)destination)->_shape;
    NSUInteger sourceLevel = 0, destinationLevel = 0;
    while (sourceLevel + 1 < from.levels && from.sizeOfLevel(sourceLevel).width > to.width) sourceLevel++;
    while (destinationLevel + 1 < to.levels && to.sizeOfLevel(destinationLevel).width > from.width) destinationLevel++;
    [self copyFromTexture:source sourceSlice:0 sourceLevel:sourceLevel
                toTexture:destination destinationSlice:0 destinationLevel:destinationLevel
               sliceCount:std::min(from.slices(), to.slices())
               levelCount:std::min(from.levels - sourceLevel, to.levels - destinationLevel)];
}

- (void)generateMipmapsForTexture:(id<MTLTexture>)mipmapped {
    AdrenoTexture *texture = (AdrenoTexture *)mipmapped;
    const NSUInteger slices = texture->_shape.slices();
    for (NSUInteger level = 1; level < texture->_shape.levels; level++) {
        const MTLSize from = texture->_shape.sizeOfLevel(level - 1), to = texture->_shape.sizeOfLevel(level);
        [self orderFrom:texture to:texture];
        const VkImageBlit region = {
            [texture layersOfLevel:level - 1 slice:0 count:slices],
            {{0, 0, 0}, {int32_t(from.width), int32_t(from.height), int32_t(from.depth)}},
            [texture layersOfLevel:level slice:0 count:slices],
            {{0, 0, 0}, {int32_t(to.width), int32_t(to.height), int32_t(to.depth)}},
        };
        vkCmdBlitImage(_commands, texture->_image, VK_IMAGE_LAYOUT_GENERAL, texture->_image, VK_IMAGE_LAYOUT_GENERAL, 1, &region,
                       VK_FILTER_LINEAR);
    }
}

// ---- indirect command buffers, which are the CPU's

- (void)resetCommandsInBuffer:(id<MTLIndirectCommandBuffer>)buffer withRange:(NSRange)range { [buffer resetWithRange:range]; }
- (void)optimizeIndirectCommandBuffer:(id<MTLIndirectCommandBuffer>)buffer withRange:(NSRange)range {}
- (void)copyIndirectCommandBuffer:(id<MTLIndirectCommandBuffer>)source
                      sourceRange:(NSRange)range
                      destination:(id<MTLIndirectCommandBuffer>)destination
                 destinationIndex:(NSUInteger)index {
    [(AdrenoIndirectCommands *)source copyRange:range to:(AdrenoIndirectCommands *)destination at:index];
}

// ---- order

- (void)waitForFence:(id<MTLFence>)fence { [_owner waitForFence:(AdrenoFence *)fence before:bit(UnitTransfer)]; }
- (void)updateFence:(id<MTLFence>)fence { [_owner updateFence:(AdrenoFence *)fence after:bit(UnitTransfer)]; }
- (void)barrierAfterQueueStages:(MTLStages)after beforeStages:(MTLStages)before { _owner->_hazards.wait(everyUnit, bit(UnitTransfer)); }
- (void)insertSplit {}

// The CPU sees the GPU's writes once the command buffer is done, and every reader finds the layout a texture has.
- (void)synchronizeResource:(id<MTLResource>)resource {}
- (void)synchronizeTexture:(id<MTLTexture>)texture slice:(NSUInteger)slice level:(NSUInteger)level {}
- (void)optimizeContentsForGPUAccess:(id<MTLTexture>)texture {}
- (void)optimizeContentsForGPUAccess:(id<MTLTexture>)texture slice:(NSUInteger)slice level:(NSUInteger)level {}
- (void)optimizeContentsForCPUAccess:(id<MTLTexture>)texture {}
- (void)optimizeContentsForCPUAccess:(id<MTLTexture>)texture slice:(NSUInteger)slice level:(NSUInteger)level {}
- (void)optimizeContentsForTexture:(id<MTLTexture>)texture readAccessPattern:(NSInteger)pattern readAccessor:(NSInteger)accessor {}
- (void)optimizeContentsForTexture:(id<MTLTexture>)texture
                 readAccessPattern:(NSInteger)pattern
                      readAccessor:(NSInteger)accessor
                             slice:(NSUInteger)slice
                             level:(NSUInteger)level {}
- (void)invalidateCompressedTexture:(id<MTLTexture>)texture {}
- (void)invalidateCompressedTexture:(id<MTLTexture>)texture slice:(NSUInteger)slice level:(NSUInteger)level {}

REFUSED(fillTexture:(id<MTLTexture>)texture level:(NSUInteger)level slice:(NSUInteger)slice region:(MTLRegion)region
              bytes:(const void *)bytes length:(NSUInteger)length)
REFUSED(fillTexture:(id<MTLTexture>)texture level:(NSUInteger)level slice:(NSUInteger)slice region:(MTLRegion)region color:(MTLClearColor)color)
REFUSED(fillTexture:(id<MTLTexture>)texture level:(NSUInteger)level slice:(NSUInteger)slice region:(MTLRegion)region color:(MTLClearColor)color
        pixelFormat:(MTLPixelFormat)format)
REFUSED(sampleCountersInBuffer:(id<MTLCounterSampleBuffer>)buffer atSampleIndex:(NSUInteger)index withBarrier:(BOOL)barrier)
REFUSED(resolveCounters:(id<MTLCounterSampleBuffer>)buffer inRange:(NSRange)range destinationBuffer:(id<MTLBuffer>)destination
      destinationOffset:(NSUInteger)offset)
REFUSED(copyFromTensor:(id)source sourceOrigin:(id)sourceOrigin sourceDimensions:(id)sourceDimensions toTensor:(id)destination
     destinationOrigin:(id)origin destinationDimensions:(id)dimensions)
REFUSED(copyFromTensor:(id)source sourceOrigin:(id)sourceOrigin sourceDimensions:(id)sourceDimensions sourcePlane:(NSInteger)sourcePlane
              toTensor:(id)destination destinationOrigin:(id)origin destinationDimensions:(id)dimensions destinationPlane:(NSInteger)plane)
REFUSED(copyFromTensor:(id)source sourceSlice:(MTLTensorSlice)sourceSlice toTensor:(id)destination destinationSlice:(MTLTensorSlice)destinationSlice)

@end
