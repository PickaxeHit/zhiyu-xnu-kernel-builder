// SPDX-License-Identifier: BSD-2-Clause-Patent
#import "CommandBuffer.h"
#import "BlitEncoder.h"
#import "ComputeEncoder.h"
#import "Events.h"
#import "ParallelRenderEncoder.h"
#import "RenderEncoder.h"
#import "ResidencySet.h"

#include <algorithm>
#include <mach/mach_time.h>
#include <os/lock.h>

namespace {

// Two GPU timestamps for each command buffer in flight.
class Timestamps {
public:
    static constexpr uint32_t none = UINT32_MAX;

    uint32_t take(adreno::Device *gpu) {
        os_unfair_lock_lock(&_lock);
        if (!_pool) {
            const VkQueryPoolCreateInfo info = {
                .sType = VK_STRUCTURE_TYPE_QUERY_POOL_CREATE_INFO,
                .queryType = VK_QUERY_TYPE_TIMESTAMP,
                .queryCount = 2 * pairs,
            };
            if (vkCreateQueryPool(gpu->handle, &info, nullptr, &_pool) == VK_SUCCESS)
                for (uint32_t i = 0; i < pairs; i++) _free.push_back(2 * i);
        }
        const uint32_t pair = _free.empty() ? none : _free.back();
        if (pair != none) _free.pop_back();
        os_unfair_lock_unlock(&_lock);
        return pair;
    }
    void give(uint32_t pair) {
        os_unfair_lock_lock(&_lock);
        _free.push_back(pair);
        os_unfair_lock_unlock(&_lock);
    }
    VkQueryPool pool() const { return _pool; }

private:
    static constexpr uint32_t pairs = 2048;
    os_unfair_lock _lock = OS_UNFAIR_LOCK_INIT;
    VkQueryPool _pool = VK_NULL_HANDLE;
    std::vector<uint32_t> _free;
};
Timestamps &timestamps() {
    static auto *all = new Timestamps;
    return *all;
}

}  // namespace

NSError *commandBufferError(MTLCommandBufferError code, NSString *text) {
    return [NSError errorWithDomain:MTLCommandBufferErrorDomain code:code userInfo:@{NSLocalizedDescriptionKey: text}];
}

@implementation AdrenoCommandBuffer {
    uint32_t _times;                                   // the first of its two queries
    bool _clientHandles;                               // it has scheduled handlers of the client's
}

- (instancetype)initWithQueue:(AdrenoQueue *)queue device:(AdrenoDevice *)device retainedReferences:(BOOL)retained {
    if (!(self = [super initWithQueue:queue retainedReferences:retained])) return nil;
    _device = device;
    _upkeep.begin(device);
    _times = Timestamps::none;
    return self;
}

- (void)dealloc {
    if (_times != Timestamps::none) timestamps().give(_times);
}

- (id<MTLDevice>)device { return _device; }

- (VkCommandBuffer)commands {
    if (_segments.empty() || !_segments.back().signals.empty()) _segments.emplace_back();
    VkCommandBuffer &commands = _segments.back().commands;
    if (commands) return commands;
    commands = adreno::begin(_device->_gpu, VK_COMMAND_BUFFER_LEVEL_PRIMARY, nullptr);
    _upkeep.retain(commands);
    if (_times == Timestamps::none && (_times = timestamps().take(_device->_gpu)) != Timestamps::none) {
        vkCmdResetQueryPool(commands, timestamps().pool(), _times, 2);
        vkCmdWriteTimestamp2(commands, VK_PIPELINE_STAGE_2_TOP_OF_PIPE_BIT, timestamps().pool(), _times);
    }
    return commands;
}

- (void)failWith:(NSError *)error {
    logRefusal(error.localizedDescription);
    @synchronized(self) { _failure = _failure ?: error; }
}
- (void)fail:(NSString *)reason { [self failWith:commandBufferError(MTLCommandBufferErrorInvalidResource, reason)]; }
- (void)failWithoutMemoryFor:(NSString *)what {
    const bool lost = adreno::lost(_device->_gpu);     // which gives nobody memory
    [self failWith:commandBufferError(lost ? MTLCommandBufferErrorDeviceRemoved : MTLCommandBufferErrorOutOfMemory,
                                      [@"out of memory for " stringByAppendingString:what])];
}

- (void)refuse:(SEL)method { [self fail:NSStringFromSelector(method)]; }

// Nothing here is protected content's own, so what asks for its protection is drawn like the rest.
- (NSUInteger)protectionOptions { return 0; }
- (void)setProtectionOptions:(NSUInteger)options {}

- (void)close {
    VkCommandBuffer last = VK_NULL_HANDLE;
    for (const Segment &segment : _segments)
        if (segment.commands) last = segment.commands;
    if (!last && _segments.empty()) _segments.emplace_back();
    if (_times != Timestamps::none)
        vkCmdWriteTimestamp2(last, VK_PIPELINE_STAGE_2_ALL_COMMANDS_BIT, timestamps().pool(), _times + 1);
    // What later command buffers find in memory is what this one left there, so no hazard reaches from one into the next.
    Barrier everything;
    everything.add(everyUnit, everyUnit);
    for (const Segment &segment : _segments) {
        if (!segment.commands) continue;
        record(segment.commands, everything);
        if (vkEndCommandBuffer(segment.commands) != VK_SUCCESS) [self failWithoutMemoryFor:@"commands"];
    }
    if (_upkeep.lacksMemory()) [self failWithoutMemoryFor:@"arguments"];
    _hazards.forEach([&](AdrenoMemory *memory, bool) { if (memory->_givenUp) [self failWithoutMemoryFor:@"a resource that was purgeable"]; });
    // From here until it is done, and no longer, or their owners would find no surface free for the next frame.
    _hazards.forEach([](AdrenoMemory *memory, bool) { if (memory->_surface) IOSurfaceIncrementUseCount(memory->_surface); });
}

// ---- handlers of the client's that run once it is scheduled

- (void)addScheduledHandler:(MTLCommandBufferHandler)handler {
    _clientHandles = true;
    [super addScheduledHandler:handler];
}
// The base class presents in such a handler too, but one that wants nothing of the client's.
#define PRESENT(...) { const bool clientHandles = _clientHandles; [super __VA_ARGS__]; _clientHandles = clientHandles; }
- (void)presentDrawable:(id<MTLDrawable>)drawable PRESENT(presentDrawable:drawable)
- (void)presentDrawable:(id<MTLDrawable>)drawable options:(NSDictionary *)options PRESENT(presentDrawable:drawable options:options)
- (void)presentDrawable:(id<MTLDrawable>)drawable atTime:(CFTimeInterval)time PRESENT(presentDrawable:drawable atTime:time)
- (void)presentDrawable:(id<MTLDrawable>)drawable afterMinimumDuration:(CFTimeInterval)duration
    PRESENT(presentDrawable:drawable afterMinimumDuration:duration)

- (bool)mayHandleHere { return !_clientHandles || _waiter == pthread_self(); }

- (void)finishWithError:(NSError *)error {
    [self waitUntilScheduled];                         // whose handlers may be running elsewhere
    uint64_t start = mach_absolute_time(), end = start, ticks[2];
    if (_times != Timestamps::none && !error && !_failure &&
        vkGetQueryPoolResults(_device->_gpu->handle, timestamps().pool(), _times, 2, sizeof ticks, ticks, sizeof ticks[0],
                              VK_QUERY_RESULT_64_BIT) == VK_SUCCESS) {
        start = adreno::hostTime(_device->_gpu, ticks[0]);
        end = adreno::hostTime(_device->_gpu, ticks[1]);
    }
    // A client may keep the command buffer long after; what it used is free from here on.
    _hazards.forEach([](AdrenoMemory *memory, bool) { if (memory->_surface) IOSurfaceDecrementUseCount(memory->_surface); });
    _upkeep.release();
    _hazards.clear();
    _segments.clear();
    _updatedFences.clear();
    _residencySets.clear();
    [(AdrenoQueue *)self.commandQueue commandBufferDidComplete:self startTime:start completionTime:end error:_failure ?: error];
}

- (void)waitUntilCompleted {
    [self waitUntilScheduled];
    if (_value) [(AdrenoQueue *)self.commandQueue waitForValue:_value];
    [super waitUntilCompleted];
}

// ---- encoders

- (id<MTLBlitCommandEncoder>)blitCommandEncoder { return [[AdrenoBlitEncoder alloc] initWithCommandBuffer:self]; }
- (id<MTLBlitCommandEncoder>)blitCommandEncoderWithDescriptor:(MTLBlitPassDescriptor *)descriptor { return self.blitCommandEncoder; }

- (id<MTLComputeCommandEncoder>)computeCommandEncoderWithDispatchType:(MTLDispatchType)type {
    return [[AdrenoComputeEncoder alloc] initWithCommandBuffer:self dispatchType:type];
}
- (id<MTLComputeCommandEncoder>)computeCommandEncoder { return [self computeCommandEncoderWithDispatchType:MTLDispatchTypeSerial]; }
- (id<MTLComputeCommandEncoder>)computeCommandEncoderWithDescriptor:(MTLComputePassDescriptor *)descriptor {
    return [self computeCommandEncoderWithDispatchType:descriptor.dispatchType];
}

- (id<MTLRenderCommandEncoder>)renderCommandEncoderWithDescriptor:(MTLRenderPassDescriptor *)descriptor {
    return [[AdrenoRenderEncoder alloc] initWithCommandBuffer:self descriptor:descriptor];
}
- (id<MTLParallelRenderCommandEncoder>)parallelRenderCommandEncoderWithDescriptor:(MTLRenderPassDescriptor *)descriptor {
    return [[AdrenoParallelRenderEncoder alloc] initWithCommandBuffer:self renderPassDescriptor:descriptor];
}

- (id<MTLResourceStateCommandEncoder>)resourceStateCommandEncoder {
    [self fail:@"resourceStateCommandEncoder: this GPU has no sparse textures"];
    return nil;
}
- (id<MTLAccelerationStructureCommandEncoder>)accelerationStructureCommandEncoder {
    [self fail:@"accelerationStructureCommandEncoder: this GPU has no ray tracing"];
    return nil;
}
- (id<MTLAccelerationStructureCommandEncoder>)accelerationStructureCommandEncoderWithDescriptor:
    (MTLAccelerationStructurePassDescriptor *)descriptor {
    return self.accelerationStructureCommandEncoder;
}

// ---- events and fences

- (void)encodeWaitForEvent:(id<MTLEvent>)event value:(uint64_t)value {
    if (_segments.empty() || _segments.back().commands || !_segments.back().signals.empty()) _segments.emplace_back();
    _segments.back().waits.push_back({((AdrenoEvent *)event)->_event, value});
    _upkeep.retain((id)event);
}
- (void)encodeSignalEvent:(id<MTLEvent>)event value:(uint64_t)value {
    if (_segments.empty()) _segments.emplace_back();
    _segments.back().signals.push_back({((AdrenoEvent *)event)->_event, value});
    _upkeep.retain((id)event);
}
- (void)encodeSignalEvent:(id<MTLEvent>)event value:(uint64_t)value agentMask:(uint64_t)agents {
    [self encodeSignalEvent:event value:value];
}
- (void)encodeSignalEventScheduled:(id<MTLSharedEvent>)event value:(uint64_t)value {
    [super addScheduledHandler:^(id<MTLCommandBuffer>) { event.signaledValue = value; }];
}
REFUSED_OBJECT(debugCommandEncoder)
REFUSED(encodeConditionalAbortEvent:(id<MTLEvent>)event)
REFUSED(encodeWaitForEvent:(id<MTLEvent>)event value:(uint64_t)value timeout:(uint32_t)timeout)

- (void)updateFence:(AdrenoFence *)fence after:(Units)units {
    const auto known = std::ranges::find(_updatedFences, fence, &std::pair<AdrenoFence *, Units>::first);
    if (known == _updatedFences.end()) _updatedFences.push_back({fence, units});
    else known->second |= units;
}

- (void)waitForFence:(AdrenoFence *)fence before:(Units)units {
    for (const auto &[updated, by] : _updatedFences)
        if (updated == fence) _hazards.wait(by, units);
}

// ---- what a command buffer is asked besides

- (void)useResidencySet:(id<MTLResidencySet>)set {
    @synchronized(self) { _residencySets.push_back((AdrenoResidencySet *)set); }
}
- (void)useResidencySets:(const id<MTLResidencySet> __unsafe_unretained [])sets count:(NSUInteger)count {
    for (NSUInteger i = 0; i < count; i++) [self useResidencySet:sets[i]];
}

- (void)commitWithDeadline:(uint64_t)deadline { [self commit]; }
- (void)setResponsibleTaskIDs:(const uint32_t *)tasks count:(uint32_t)count {}
- (void)addPurgedHeap:(id<MTLHeap>)heap {}
- (void)addPurgedResource:(id<MTLResource>)resource {}

@end
