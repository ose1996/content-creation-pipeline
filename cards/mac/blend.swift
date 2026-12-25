// blend <from> <to> <out> <n>: mixes from001.jpg... into to001.jpg... over n pictures, for a dissolve or a fade.
import CoreGraphics
import Foundation
import ImageIO

func load(_ path: String) -> CGImage {
    let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil)!
    return CGImageSourceCreateImageAtIndex(source, 0, nil)!
}

let args = CommandLine.arguments
let count = Int(args[4])!
for k in 1...count {
    let name = String(format: "%03d.jpg", k)
    let from = load(args[1] + name), to = load(args[2] + name)
    let area = CGRect(x: 0, y: 0, width: from.width, height: from.height)
    let page = CGContext(data: nil, width: from.width, height: from.height, bitsPerComponent: 8, bytesPerRow: 0,
                         space: from.colorSpace!, bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)!
    page.draw(from, in: area)
    page.setAlpha(CGFloat(k) / CGFloat(count + 1))
    page.draw(to, in: area)
    let out = CGImageDestinationCreateWithURL(URL(fileURLWithPath: args[3] + name) as CFURL, "public.jpeg" as CFString, 1, nil)!
    CGImageDestinationAddImage(out, page.makeImage()!, [kCGImageDestinationLossyCompressionQuality: 0.97] as CFDictionary)
    if !CGImageDestinationFinalize(out) { exit(1) }
}
