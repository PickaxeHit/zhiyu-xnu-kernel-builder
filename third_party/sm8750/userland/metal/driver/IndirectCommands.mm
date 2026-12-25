// SPDX-License-Identifier: BSD-2-Clause-Patent
#import "IndirectCommands.h"
#import "ComputeEncoder.h"
#import "RenderEncoder.h"

#include <algorithm>

namespace {

// What a command can set, in the order it is set.
enum Setting : uint32_t {
    SetPipeline, SetRegion, SetVertexBuffer = 0x100, SetFragmentBuffer = 0x200, SetKernelBuffer = 0x300, SetThreadgroupMemory = 0x400,
};

}  // namespace

@interface AdrenoIndirectRenderCommand : _MTLIndirectRenderCommand
- (instancetype)initWithCommands:(AdrenoIndirectCommands *)commands index:(NSUInteger)index;
@end
@interface AdrenoIndirectComputeCommand : _MTLIndirectComputeCommand
- (instancetype)initWithCommands:(AdrenoIndirectCommands *)commands index:(NSUInteger)index;
@end

@implementation AdrenoIndirectCommands {
    AdrenoDevice *__unsafe_unretained _device;
    MTLResourceOptions _options;
}

- (instancetype)initWithDevice:(AdrenoDevice *)device
                    descriptor:(MTLIndirectCommandBufferDescriptor *)descriptor
                         count:(NSUInteger)count
                       options:(MTLResourceOptions)options {
    if (!(self = [super init])) return nil;
    _device = device;
    _options = options;
    constexpr MTLIndirectCommandType dispatches = MTLIndirectCommandTypeConcurrentDispatch | MTLIndirectCommandTypeConcurrentDispatchThreads;
    if (descriptor.commandTypes & dispatches) _compute.resize(count);
    else _render.resize(count);
    return self;
}

- (NSUInteger)size { return std::max(_render.size(), _compute.size()); }

- (id<MTLIndirectRenderCommand>)indirectRenderCommandAtIndex:(NSUInteger)index {
    return index < _render.size() ? [[AdrenoIndirectRenderCommand alloc] initWithCommands:self index:index] : nil;
}
- (id<MTLIndirectComputeCommand>)indirectComputeCommandAtIndex:(NSUInteger)index {
    return index < _compute.size() ? [[AdrenoIndirectComputeCommand alloc] initWithCommands:self index:index] : nil;
}

- (void)resetWithRange:(NSRange)range {
    for (NSUInteger i = range.location; i < NSMaxRange(range); i++) {
        if (i < _render.size()) _render[i] = {};
        if (i < _compute.size()) _compute[i] = {};
    }
}

- (void)copyRange:(NSRange)range to:(AdrenoIndirectCommands *)other at:(NSUInteger)index {
    const auto copy = [&](const auto &from, auto &to) {
        if (NSMaxRange(range) <= from.size() && index + range.length <= to.size())
            std::copy_n(from.begin() + range.location, range.length, to.begin() + index);
    };
    copy(_render, other->_render);
    copy(_compute, other->_compute);
    other->_refused = other->_refused ?: _refused;
}

- (bool)executeRange:(NSRange)range inRenderEncoder:(AdrenoRenderEncoder *)encoder {
    if (_refused || NSMaxRange(range) > _render.size()) return false;
    for (NSUInteger i = range.location; i < NSMaxRange(range); i++) {
        const auto &command = _render[i];
        if (!command.run) continue;
        for (const auto &[setting, call] : command.state) call(encoder);
        command.run(encoder);
    }
    return true;
}

- (bool)executeRange:(NSRange)range inComputeEncoder:(AdrenoComputeEncoder *)encoder {
    if (_refused || NSMaxRange(range) > _compute.size()) return false;
    for (NSUInteger i = range.location; i < NSMaxRange(range); i++) {
        const auto &command = _compute[i];
        if (command.barrier) [encoder memoryBarrierWithScope:MTLBarrierScopeBuffers | MTLBarrierScopeTextures];
        if (!command.run) continue;
        for (const auto &[setting, call] : command.state) call(encoder);
        command.run(encoder);
    }
    return true;
}

- (id<MTLDevice>)device { return _device; }
- (MTLResourceOptions)resourceOptions { return _options; }
- (MTLStorageMode)storageMode { return MTLStorageMode((_options & MTLResourceStorageModeMask) >> MTLResourceStorageModeShift); }
- (MTLCPUCacheMode)cpuCacheMode { return MTLCPUCacheMode(_options & MTLResourceCPUCacheModeMask); }
- (MTLHazardTrackingMode)hazardTrackingMode { return MTLHazardTrackingModeUntracked; }
- (NSUInteger)allocatedSize { return 0; }              // on the GPU
- (id<MTLHeap>)heap { return nil; }
- (NSUInteger)heapOffset { return 0; }
- (void)makeAliasable {}
- (BOOL)isAliasable { return NO; }
- (BOOL)doesAliasResource:(id<MTLResource>)resource { return NO; }
- (BOOL)doesAliasAnyResources:(const id<MTLResource> __unsafe_unretained [])resources count:(NSUInteger)count { return NO; }
- (BOOL)doesAliasAllResources:(const id<MTLResource> __unsafe_unretained [])resources count:(NSUInteger)count { return NO; }
// The GPU never holds it: its commands are copied into those of the encoder that executes them.
- (BOOL)isComplete { return YES; }
- (BOOL)isWriteComplete { return YES; }
- (void)waitUntilComplete {}
- (MTLPurgeableState)setPurgeableState:(MTLPurgeableState)state { return MTLPurgeableStateNonVolatile; }
- (kern_return_t)setOwnerWithIdentity:(task_id_token_t)token { return KERN_NOT_SUPPORTED; }

- (MTLResourceID)gpuResourceID {
    logRefusal(@"an indirect command buffer in an argument buffer");
    return {0};
}
- (uint64_t)gpuHandle { return self.gpuResourceID._impl; }
- (uint64_t)uniqueIdentifier { return 0; }
- (void)getHeader:(void **)header headerSize:(NSUInteger *)size {
    *header = nullptr;
    *size = 0;
}

@end

// ---- render commands

@implementation AdrenoIndirectRenderCommand {
    AdrenoIndirectCommands *_commands;
    NSUInteger _index;
}

- (instancetype)initWithCommands:(AdrenoIndirectCommands *)commands index:(NSUInteger)index {
    if ((self = [super init])) {
        _commands = commands;
        _index = index;
    }
    return self;
}

using RenderCall = IndirectCommand<AdrenoRenderEncoder *>::Call;
- (void)set:(uint32_t)setting to:(RenderCall)call __attribute__((objc_direct)) { _commands->_render[_index].state[setting] = std::move(call); }
- (void)run:(RenderCall)call __attribute__((objc_direct)) { _commands->_render[_index].run = std::move(call); }
- (void)refuse:(SEL)method {
    _commands->_refused = NSStringFromSelector(method);
    logRefusal([@"indirect command buffer: " stringByAppendingString:_commands->_refused]);
}

- (void)reset { _commands->_render[_index] = {}; }
- (void)setBarrier { _commands->_render[_index].barrier = true; }        // for mesh draws alone
- (void)clearBarrier { _commands->_render[_index].barrier = false; }

- (void)setRenderPipelineState:(id<MTLRenderPipelineState>)pipeline {
    [self set:SetPipeline to:[=](AdrenoRenderEncoder *encoder) { [encoder setRenderPipelineState:pipeline]; }];
}
- (void)setVertexBuffer:(id<MTLBuffer>)buffer offset:(NSUInteger)offset atIndex:(NSUInteger)index {
    [self set:SetVertexBuffer + index to:[=](AdrenoRenderEncoder *encoder) { [encoder setVertexBuffer:buffer offset:offset atIndex:index]; }];
}
- (void)setVertexBuffer:(id<MTLBuffer>)buffer offset:(NSUInteger)offset attributeStride:(NSUInteger)stride atIndex:(NSUInteger)index {
    [self set:SetVertexBuffer + index to:[=](AdrenoRenderEncoder *encoder) {
        [encoder setVertexBuffer:buffer offset:offset attributeStride:stride atIndex:index];
    }];
}
- (void)setFragmentBuffer:(id<MTLBuffer>)buffer offset:(NSUInteger)offset atIndex:(NSUInteger)index {
    [self set:SetFragmentBuffer + index to:[=](AdrenoRenderEncoder *encoder) { [encoder setFragmentBuffer:buffer offset:offset atIndex:index]; }];
}

- (void)drawPrimitives:(MTLPrimitiveType)type
           vertexStart:(NSUInteger)start
           vertexCount:(NSUInteger)count
         instanceCount:(NSUInteger)instances
          baseInstance:(NSUInteger)base {
    [self run:[=](AdrenoRenderEncoder *encoder) {
        [encoder drawPrimitives:type vertexStart:start vertexCount:count instanceCount:instances baseInstance:base];
    }];
}
- (void)drawIndexedPrimitives:(MTLPrimitiveType)type
                   indexCount:(NSUInteger)count
                    indexType:(MTLIndexType)indices
                  indexBuffer:(id<MTLBuffer>)buffer
            indexBufferOffset:(NSUInteger)offset
                instanceCount:(NSUInteger)instances
                   baseVertex:(NSInteger)baseVertex
                 baseInstance:(NSUInteger)baseInstance {
    [self run:[=](AdrenoRenderEncoder *encoder) {
        [encoder drawIndexedPrimitives:type indexCount:count indexType:indices indexBuffer:buffer indexBufferOffset:offset
                         instanceCount:instances baseVertex:baseVertex baseInstance:baseInstance];
    }];
}
- (void)drawPatches:(NSUInteger)controlPoints
                         patchStart:(NSUInteger)start
                         patchCount:(NSUInteger)count
                   patchIndexBuffer:(id<MTLBuffer>)indices
             patchIndexBufferOffset:(NSUInteger)indexOffset
                      instanceCount:(NSUInteger)instances
                       baseInstance:(NSUInteger)base
           tessellationFactorBuffer:(id<MTLBuffer>)factors
     tessellationFactorBufferOffset:(NSUInteger)factorOffset
tessellationFactorBufferInstanceStride:(NSUInteger)stride {
    [self run:[=](AdrenoRenderEncoder *encoder) {
        [encoder setTessellationFactorBuffer:factors offset:factorOffset instanceStride:stride];
        [encoder drawPatches:controlPoints patchStart:start patchCount:count patchIndexBuffer:indices patchIndexBufferOffset:indexOffset
               instanceCount:instances baseInstance:base];
    }];
}

// The state supportsExtendedIndirectRenderCommand is about; commands have the encoder's.
REFUSED(setDepthStencilState:(id<MTLDepthStencilState>)state)
REFUSED(setDepthBias:(float)bias slopeScale:(float)slope clamp:(float)clamp)
REFUSED(setDepthClipMode:(MTLDepthClipMode)mode)
REFUSED(setCullMode:(MTLCullMode)mode)
REFUSED(setFrontFacingWinding:(MTLWinding)winding)
REFUSED(setTriangleFillMode:(MTLTriangleFillMode)mode)

REFUSED(drawIndexedPatches:(NSUInteger)controlPoints patchStart:(NSUInteger)start patchCount:(NSUInteger)count
          patchIndexBuffer:(id<MTLBuffer>)patches patchIndexBufferOffset:(NSUInteger)patchOffset
   controlPointIndexBuffer:(id<MTLBuffer>)indices controlPointIndexBufferOffset:(NSUInteger)indexOffset
             instanceCount:(NSUInteger)instances baseInstance:(NSUInteger)base
  tessellationFactorBuffer:(id<MTLBuffer>)factors tessellationFactorBufferOffset:(NSUInteger)factorOffset
  tessellationFactorBufferInstanceStride:(NSUInteger)stride)
REFUSED(drawMeshThreadgroups:(MTLSize)groups threadsPerObjectThreadgroup:(MTLSize)object threadsPerMeshThreadgroup:(MTLSize)mesh)
REFUSED(drawMeshThreads:(MTLSize)threads threadsPerObjectThreadgroup:(MTLSize)object threadsPerMeshThreadgroup:(MTLSize)mesh)
REFUSED(setObjectThreadgroupMemoryLength:(NSUInteger)length atIndex:(NSUInteger)index)
REFUSED(setObjectBuffer:(id<MTLBuffer>)buffer offset:(NSUInteger)offset atIndex:(NSUInteger)index)
REFUSED(setMeshBuffer:(id<MTLBuffer>)buffer offset:(NSUInteger)offset atIndex:(NSUInteger)index)

@end

// ---- compute commands

@implementation AdrenoIndirectComputeCommand {
    AdrenoIndirectCommands *_commands;
    NSUInteger _index;
}

- (instancetype)initWithCommands:(AdrenoIndirectCommands *)commands index:(NSUInteger)index {
    if ((self = [super init])) {
        _commands = commands;
        _index = index;
    }
    return self;
}

using ComputeCall = IndirectCommand<AdrenoComputeEncoder *>::Call;
- (void)set:(uint32_t)setting to:(ComputeCall)call __attribute__((objc_direct)) { _commands->_compute[_index].state[setting] = std::move(call); }
- (void)run:(ComputeCall)call __attribute__((objc_direct)) { _commands->_compute[_index].run = std::move(call); }
- (void)refuse:(SEL)method {
    _commands->_refused = NSStringFromSelector(method);
    logRefusal([@"indirect command buffer: " stringByAppendingString:_commands->_refused]);
}

- (void)reset { _commands->_compute[_index] = {}; }
- (void)setBarrier { _commands->_compute[_index].barrier = true; }
- (void)clearBarrier { _commands->_compute[_index].barrier = false; }

- (void)setComputePipelineState:(id<MTLComputePipelineState>)pipeline {
    [self set:SetPipeline to:[=](AdrenoComputeEncoder *encoder) { [encoder setComputePipelineState:pipeline]; }];
}
- (void)setKernelBuffer:(id<MTLBuffer>)buffer offset:(NSUInteger)offset atIndex:(NSUInteger)index {
    [self set:SetKernelBuffer + index to:[=](AdrenoComputeEncoder *encoder) { [encoder setBuffer:buffer offset:offset atIndex:index]; }];
}
- (void)setThreadgroupMemoryLength:(NSUInteger)length atIndex:(NSUInteger)index {
    [self set:SetThreadgroupMemory + index to:[=](AdrenoComputeEncoder *encoder) { [encoder setThreadgroupMemoryLength:length atIndex:index]; }];
}
- (void)setStageInRegion:(MTLRegion)region {
    [self set:SetRegion to:[=](AdrenoComputeEncoder *encoder) { [encoder setStageInRegion:region]; }];
}
- (void)concurrentDispatchThreadgroups:(MTLSize)threadgroups threadsPerThreadgroup:(MTLSize)threads {
    [self run:[=](AdrenoComputeEncoder *encoder) { [encoder dispatchThreadgroups:threadgroups threadsPerThreadgroup:threads]; }];
}
- (void)concurrentDispatchThreads:(MTLSize)grid threadsPerThreadgroup:(MTLSize)threads {
    [self run:[=](AdrenoComputeEncoder *encoder) { [encoder dispatchThreads:grid threadsPerThreadgroup:threads]; }];
}

REFUSED(setImageblockWidth:(NSUInteger)width height:(NSUInteger)height)
REFUSED(setKernelBuffer:(id<MTLBuffer>)buffer offset:(NSUInteger)offset attributeStride:(NSUInteger)stride atIndex:(NSUInteger)index)

@end
