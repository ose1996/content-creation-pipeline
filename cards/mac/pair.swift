// pair <left> <right> <out> <n>: puts left0001.jpg... and right0001.jpg... beside each other on black, 1080x1920, for n pictures.
// The left one slides in from the left, the right one a moment later from the right. Where they stand is also in clip.py (PANEL) and Short.tsx.
import CoreGraphics
import Foundation
import ImageIO

func load(_ path: String) -> CGImage {
    let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil)!
    return CGImageSourceCreateImageAtIndex(source, 0, nil)!
}

let args = CommandLine.arguments
let count = Int(args[4])!
let width = 1080.0, height = 1920.0, top = 585.0, across = 534.0, down = 760.0
for k in 1...count {
    let name = String(format: "%04d.jpg", k)
    let left = load(args[1] + name), right = load(args[2] + name)
    let page = CGContext(data: nil, width: Int(width), height: Int(height), bitsPerComponent: 8, bytesPerRow: 0,
                         space: left.colorSpace!, bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)!
    page.setFillColor(red: 0, green: 0, blue: 0, alpha: 1)
    page.fill(CGRect(x: 0, y: 0, width: width, height: height))
    func away(_ late: Int) -> Double { pow(1 - min(1, max(0, Double(k - late) / 9)), 3) * (across + 12) }
    page.draw(left, in: CGRect(x: -away(0), y: height - top - down, width: across, height: down))
    page.draw(right, in: CGRect(x: width - across + away(4), y: height - top - down, width: across, height: down))
    let out = CGImageDestinationCreateWithURL(URL(fileURLWithPath: args[3] + name) as CFURL, "public.jpeg" as CFString, 1, nil)!
    CGImageDestinationAddImage(out, page.makeImage()!, [kCGImageDestinationLossyCompressionQuality: 0.97] as CFDictionary)
    if !CGImageDestinationFinalize(out) { exit(1) }
}
