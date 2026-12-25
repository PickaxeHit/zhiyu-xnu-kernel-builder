// SPDX-License-Identifier: BSD-2-Clause-Patent
// Indirect command buffers. The GPU has no way to encode or expand them, so their commands are kept as the calls to an encoder that they
// stand for and made when an encoder executes them.
#pragma once
#import "Device.h"

#include <functional>
#include <map>
#include <vector>

NS_ASSUME_NONNULL_BEGIN

@class AdrenoComputeEncoder, AdrenoRenderEncoder;

template <typename Encoder> struct IndirectCommand {
    using Call = std::function<void(Encoder)>;
    std::map<uint32_t, Call> state;                    // one call for each thing that can be set
    Call run;                                          // the draw or dispatch
    bool barrier;                                      // it waits for the commands before it
};

@interface AdrenoIndirectCommands : _MTLResource <MTLIndirectCommandBuffer> {
@public
    std::vector<IndirectCommand<AdrenoRenderEncoder *>> _render;
    std::vector<IndirectCommand<AdrenoComputeEncoder *>> _compute;
    NSString *_Nullable _refused;                      // a method that has no such call
}
- (instancetype)initWithDevice:(AdrenoDevice *)device
                    descriptor:(MTLIndirectCommandBufferDescriptor *)descriptor
                         count:(NSUInteger)count
                       options:(MTLResourceOptions)options;
- (bool)executeRange:(NSRange)range inRenderEncoder:(AdrenoRenderEncoder *)encoder;
- (bool)executeRange:(NSRange)range inComputeEncoder:(AdrenoComputeEncoder *)encoder;
- (void)copyRange:(NSRange)range to:(AdrenoIndirectCommands *)other at:(NSUInteger)index;
@end

NS_ASSUME_NONNULL_END
