import CoreML
import Foundation
import Vapor
import WhisperKit

struct TranscriptionForm: Content {
    var file: File
    var language: String?
    var prompt: String?
}

struct Transcript: Content {
    var text: String
}

guard CommandLine.arguments.count == 4, let port = Int(CommandLine.arguments[2]) else {
    throw Abort(.badRequest, reason: "Expected a model directory, port and log file")
}
guard freopen(CommandLine.arguments[3], "a", stderr) != nil else {
    throw Abort(.internalServerError, reason: "Could not open the local Whisper log")
}
dup2(fileno(stderr), STDOUT_FILENO)
let folder = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
let compute = ModelComputeOptions(melCompute: .cpuOnly, audioEncoderCompute: .cpuAndNeuralEngine,
                                  textDecoderCompute: .cpuAndNeuralEngine)
let whisper = try await WhisperKit(WhisperKitConfig(
    modelFolder: folder.path, tokenizerFolder: folder, computeOptions: compute,
    verbose: false, prewarm: false, load: true, download: false
))

let app = try await Application.make(.production)
app.environment.arguments = ["SpeakrWhisper"]
app.http.server.configuration.hostname = "127.0.0.1"
app.http.server.configuration.port = port
app.get("health") { _ in ["model": folder.lastPathComponent, "pid": String(getpid())] }
app.on(.POST, "inference", body: .collect(maxSize: "1gb")) { request async throws -> Transcript in
    let form = try request.content.decode(TranscriptionForm.self)
    let file = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".wav")
    defer { try? FileManager.default.removeItem(at: file) }
    try Data(form.file.data.readableBytesView).write(to: file, options: .atomic)
    var options = DecodingOptions(language: form.language, usePrefillPrompt: true,
                                  detectLanguage: form.language == nil, skipSpecialTokens: true)
    if let prompt = form.prompt, !prompt.isEmpty, let tokenizer = whisper.tokenizer {
        options.promptTokens = tokenizer.encode(text: " " + prompt.trimmingCharacters(in: .whitespaces))
            .filter { $0 < tokenizer.specialTokens.specialTokenBegin }
    }
    let results = try await whisper.transcribe(audioPath: file.path, decodeOptions: options)
    if let timing = results.first?.timings {
        request.logger.info("Core ML first result timings (seconds): mel=\(timing.logmels), encode=\(timing.encoding), decode=\(timing.decodingLoop)")
    }
    return Transcript(text: results.flatMap(\.segments).map(\.text).joined(separator: "\n"))
}
app.logger.notice("Loaded \(folder.lastPathComponent), Core ML encoder and decoder use CPU and Neural Engine compute units")
do {
    try await app.execute()
} catch {
    try? await app.asyncShutdown()
    throw error
}
try await app.asyncShutdown()
