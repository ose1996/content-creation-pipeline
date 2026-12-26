// play <file>: does the Mac's own player engine open this file and read every track to the end? Prints JSON.
import AVFoundation

let asset = AVURLAsset(url: URL(fileURLWithPath: CommandLine.arguments[1]))
var tracks: [[String: Any]] = []
for track in asset.tracks {
    let settings: [String: Any] = track.mediaType == .video
        ? [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA] : [AVFormatIDKey: kAudioFormatLinearPCM]
    var samples = 0
    var complete = false
    if let reader = try? AVAssetReader(asset: asset) {
        let output = AVAssetReaderTrackOutput(track: track, outputSettings: settings)
        reader.add(output)
        reader.startReading()
        while output.copyNextSampleBuffer() != nil { samples += 1 }
        complete = reader.status == .completed
    }
    tracks.append(["type": track.mediaType.rawValue, "samples": samples, "complete": complete])
}
let answer: [String: Any] = ["playable": asset.isPlayable, "seconds": asset.duration.seconds, "tracks": tracks]
print(String(data: try! JSONSerialization.data(withJSONObject: answer), encoding: .utf8)!)
