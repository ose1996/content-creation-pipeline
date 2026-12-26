// page <out> <count> <pictures> <x> <y> <zoom> <side> [the same five again]: one or two running videos on a black 1080x1920 page, x and y from
// the top left. It grows to <zoom> times its size inside its own frame, drifting to one side: 0 is left, 1 is right. A zoom of 1 leaves it alone.
// Each name stands for name0001.jpg, name0002.jpg and so on. One that ends early keeps its last picture.
import CoreGraphics
import Foundation
import ImageIO

let args = CommandLine.arguments
let space = CGColorSpace(name: CGColorSpace.sRGB)!
let places = stride(from: 3, to: args.count, by: 5).map { i in (args[i], (1...4).map { Double(args[i + $0])! }) }
var last = [CGImage?](repeating: nil, count: places.count)
let count = Int(args[2])!
for n in 1...count {
    autoreleasepool {
        let number = String(format: "%04d.jpg", n)
        let page = CGContext(data: nil, width: 1080, height: 1920, bitsPerComponent: 8, bytesPerRow: 0, space: space,
                             bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)!
        page.interpolationQuality = .high
        page.setFillColor(red: 0, green: 0, blue: 0, alpha: 1)
        page.fill(CGRect(x: 0, y: 0, width: 1080, height: 1920))
        for (i, (name, at)) in places.enumerated() {
            if let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: name + number) as CFURL, nil),
               let picture = CGImageSourceCreateImageAtIndex(source, 0, nil) { last[i] = picture }
            guard let picture = last[i] else { exit(1) }
            let (w, h) = (Double(picture.width), Double(picture.height)), frame = CGRect(x: at[0], y: 1920 - at[1] - h, width: w, height: h)
            let more = (at[2] - 1) * Double(n - 1) / Double(max(count - 1, 1))         // most of what is lost is at the bottom: the head stays
            page.saveGState()
            page.clip(to: frame)
            page.draw(picture, in: CGRect(x: frame.minX - w * more * at[3], y: frame.minY - h * more * 0.85, width: w * (1 + more), height: h * (1 + more)))
            page.restoreGState()
        }
        let out = CGImageDestinationCreateWithURL(URL(fileURLWithPath: args[1] + number) as CFURL, "public.jpeg" as CFString, 1, nil)!
        CGImageDestinationAddImage(out, page.makeImage()!, [kCGImageDestinationLossyCompressionQuality: 0.95] as CFDictionary)
        if !CGImageDestinationFinalize(out) { exit(1) }
    }
}
