// photo <in> <out.jpg>: the photo as it is seen, the right way up, at most 2400 pixels long, even sides. Prints the day and time the camera wrote in it.
import CoreGraphics
import Foundation
import ImageIO

let args = CommandLine.arguments
guard let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: args[1]) as CFURL, nil),
      let photo = CGImageSourceCreateThumbnailAtIndex(source, 0, [kCGImageSourceCreateThumbnailFromImageAlways: true, kCGImageSourceCreateThumbnailWithTransform: true,
                                                                  kCGImageSourceThumbnailMaxPixelSize: 2400] as CFDictionary) else { exit(1) }
let w = photo.width / 2 * 2, h = photo.height / 2 * 2
let page = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0, space: CGColorSpace(name: CGColorSpace.sRGB)!,
                     bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)!
page.draw(photo, in: CGRect(x: 0, y: 0, width: photo.width, height: photo.height))
let out = CGImageDestinationCreateWithURL(URL(fileURLWithPath: args[2]) as CFURL, "public.jpeg" as CFString, 1, nil)!
CGImageDestinationAddImage(out, page.makeImage()!, [kCGImageDestinationLossyCompressionQuality: 0.95] as CFDictionary)
if !CGImageDestinationFinalize(out) { exit(1) }
let about = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [String: Any]
print((about?["{Exif}"] as? [String: Any])?["DateTimeOriginal"] as? String ?? "")
