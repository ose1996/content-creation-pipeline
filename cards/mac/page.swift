// page <out.jpg> <photo.jpg> <x> <y> [<photo.jpg> <x> <y>]: one or two photos on a black 1080x1920 page, x and y from the top left.
import CoreGraphics
import Foundation
import ImageIO

let args = CommandLine.arguments
let page = CGContext(data: nil, width: 1080, height: 1920, bitsPerComponent: 8, bytesPerRow: 0,
                     space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)!
page.setFillColor(red: 0, green: 0, blue: 0, alpha: 1)
page.fill(CGRect(x: 0, y: 0, width: 1080, height: 1920))
for i in stride(from: 2, to: args.count, by: 3) {
    let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: args[i]) as CFURL, nil)!
    let photo = CGImageSourceCreateImageAtIndex(source, 0, nil)!
    page.draw(photo, in: CGRect(x: Double(args[i + 1])!, y: 1920 - Double(args[i + 2])! - Double(photo.height), width: Double(photo.width), height: Double(photo.height)))
}
let out = CGImageDestinationCreateWithURL(URL(fileURLWithPath: args[1]) as CFURL, "public.jpeg" as CFString, 1, nil)!
CGImageDestinationAddImage(out, page.makeImage()!, [kCGImageDestinationLossyCompressionQuality: 0.97] as CFDictionary)
if !CGImageDestinationFinalize(out) { exit(1) }
