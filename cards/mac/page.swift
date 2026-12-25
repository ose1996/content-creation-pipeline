// page <out> <count> <pictures> <x> <y> [<pictures> <x> <y>]: one or two running videos on a black 1080x1920 page, x and y from the top left.
// Each name stands for name0001.jpg, name0002.jpg and so on. One that ends early keeps its last picture.
import CoreGraphics
import Foundation
import ImageIO

let args = CommandLine.arguments
let space = CGColorSpace(name: CGColorSpace.sRGB)!
let places = stride(from: 3, to: args.count, by: 3).map { (args[$0], Double(args[$0 + 1])!, Double(args[$0 + 2])!) }
var last = [CGImage?](repeating: nil, count: places.count)
for n in 1...Int(args[2])! {
    autoreleasepool {
        let number = String(format: "%04d.jpg", n)
        let page = CGContext(data: nil, width: 1080, height: 1920, bitsPerComponent: 8, bytesPerRow: 0, space: space,
                             bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)!
        page.setFillColor(red: 0, green: 0, blue: 0, alpha: 1)
        page.fill(CGRect(x: 0, y: 0, width: 1080, height: 1920))
        for (i, (name, x, y)) in places.enumerated() {
            if let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: name + number) as CFURL, nil),
               let picture = CGImageSourceCreateImageAtIndex(source, 0, nil) { last[i] = picture }
            guard let picture = last[i] else { exit(1) }
            page.draw(picture, in: CGRect(x: x, y: 1920 - y - Double(picture.height), width: Double(picture.width), height: Double(picture.height)))
        }
        let out = CGImageDestinationCreateWithURL(URL(fileURLWithPath: args[1] + number) as CFURL, "public.jpeg" as CFString, 1, nil)!
        CGImageDestinationAddImage(out, page.makeImage()!, [kCGImageDestinationLossyCompressionQuality: 0.95] as CFDictionary)
        if !CGImageDestinationFinalize(out) { exit(1) }
    }
}
