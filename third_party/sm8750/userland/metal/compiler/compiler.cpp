// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "compiler.h"
#include "machine_code.h"

#include <llvm/Bitcode/BitcodeReader.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/Support/MemoryBuffer.h>

namespace compiler {

struct Compiler::State {
    CodeGenerator generator;
};

Compiler::Compiler(std::unique_ptr<State> state) : state(std::move(state)) {}
Compiler::~Compiler() = default;

std::unique_ptr<Compiler> Compiler::create(std::string &error) try {
    return std::unique_ptr<Compiler>(new Compiler(std::make_unique<State>()));
} catch (const std::exception &e) {
    error = e.what();
    return nullptr;
}

std::variant<std::vector<uint8_t>, std::string> Compiler::compile(std::span<const uint8_t> bitcode, const shader::CompileKey &key) try {
    llvm::LLVMContext context;
    llvm::StringRef bytes(reinterpret_cast<const char *>(bitcode.data()), bitcode.size());
    auto module = llvm::parseBitcodeFile(llvm::MemoryBufferRef(bytes, "function"), context);
    if (!module) return "The function's bitcode cannot be read: " + llvm::toString(module.takeError());
    const EntryPoint entry = readEntryPoint(**module);
    if (entry.stage != key.stage) return "The function is not of the stage its key names";
    if (key.codedTextures && key.stage == shader::Stage::Vertex) return "Textures of video or BGR10_XR are not supported in vertex functions";
    if (entry.patchVertices != key.tessellation.vertices) return "The function is not made for the pipeline's patches";

    auto [stages, stage] = Translator(entry, **module, key, state->generator.options()).run();
    std::vector<uint8_t> code;
    state->generator.generate(std::move(stages), key, entry.maxTotalThreads, stage, code);

    std::vector<uint8_t> reply(sizeof stage + code.size());
    memcpy(reply.data(), &stage, sizeof stage);
    memcpy(reply.data() + sizeof stage, code.data(), code.size());
    return reply;
} catch (const std::exception &e) {
    return std::string(e.what());
}

}  // namespace compiler
