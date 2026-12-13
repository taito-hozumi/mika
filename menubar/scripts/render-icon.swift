// Draw every resolution at its native scale, including a simplified 16pt mark.
import AppKit

let directory = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
let space = CGColorSpace(name: CGColorSpace.sRGB)!

func color(_ hex: Int, _ alpha: CGFloat = 1) -> CGColor {
  let rgb = [16, 8, 0].map { CGFloat((hex >> $0) & 255) / 255 }
  return CGColor(colorSpace: space, components: rgb + [alpha])!
}

func render(points: Int, scale: Int) throws {
  let pixels = points * scale
  let ctx = CGContext(
    data: nil, width: pixels, height: pixels, bitsPerComponent: 8, bytesPerRow: 0,
    space: space, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
  let factor = CGFloat(pixels) / 1024
  ctx.scaleBy(x: factor, y: factor)
  func gradient(_ colors: [CGColor], from: CGPoint, to: CGPoint) {
    ctx.drawLinearGradient(
      CGGradient(colorsSpace: space, colors: colors as CFArray, locations: nil)!,
      start: from, end: to, options: [.drawsBeforeStartLocation, .drawsAfterEndLocation])
  }

  // Continuous corners with the macOS icon grid's optical margins.
  let tile = CGMutablePath()
  tile.move(to: CGPoint(x: 512, y: 100))
  for i in 0..<4 {
    let t = CGAffineTransform(translationX: 512, y: 512).rotated(by: CGFloat(i) * .pi / 2)
    tile.addLine(to: CGPoint(x: 145, y: -412), transform: t)
    tile.addCurve(
      to: CGPoint(x: 412, y: -145), control1: CGPoint(x: 342, y: -412),
      control2: CGPoint(x: 412, y: -342), transform: t)
  }
  tile.closeSubpath()
  ctx.saveGState()
  ctx.setShadow(
    offset: CGSize(width: 0, height: -12 * factor), blur: 23 * factor,
    color: color(0x020818, 0.35))
  ctx.addPath(tile)
  ctx.setFillColor(color(0x10182C))
  ctx.fillPath()
  ctx.restoreGState()
  ctx.addPath(tile)
  ctx.clip()
  gradient(
    [color(0x144453), color(0x0B1A30), color(0x23234E)],
    from: CGPoint(x: 110, y: 925), to: CGPoint(x: 835, y: 90))
  if points >= 64 {
    ctx.setLineWidth(2)
    ctx.setStrokeColor(color(0x9BF6F4, 0.085))
    for radius in stride(from: 155, through: 725, by: 95) {
      ctx.strokeEllipse(
        in: CGRect(
          x: 667 - radius, y: 512 - radius,
          width: 2 * radius, height: 2 * radius))
    }
    ctx.addPath(tile)
    ctx.setLineWidth(10)
    ctx.setStrokeColor(color(0xC4F3FF, 0.16))
    ctx.strokePath()
  }

  let bars = CGMutablePath()
  let small = points == 16
  let heights: [CGFloat] =
    small ? [192, 512, 256, 384, 128] : [108, 242, 492, 340, 164, 312, 432, 226, 94]
  let width: CGFloat = small ? 77 : 52
  let step: CGFloat = small ? 128 : 78
  for (i, height) in heights.enumerated() {
    let x = 512 + CGFloat(i - heights.count / 2) * step
    bars.addRoundedRect(
      in: CGRect(
        x: x - width / 2, y: 512 - height / 2, width: width,
        height: height), cornerWidth: width / 2, cornerHeight: width / 2)
  }
  ctx.setShadow(offset: .zero, blur: 38 * factor, color: color(0x54D9FF, 0.35))
  ctx.addPath(bars)
  ctx.setFillColor(color(0x60EEDD))
  ctx.fillPath()
  ctx.addPath(bars)
  ctx.clip()
  gradient(
    [color(0x33E3BC), color(0x79F9EE), color(0x76C2FF), color(0xA297FF)],
    from: CGPoint(x: 202, y: 589), to: CGPoint(x: 813, y: 435))
  let bitmap = NSBitmapImageRep(cgImage: ctx.makeImage()!)
  let suffix = scale == 2 ? "@2x" : ""
  let url = directory.appendingPathComponent("icon_\(points)x\(points)\(suffix).png")
  try bitmap.representation(using: .png, properties: [:])!.write(to: url)
}

for points in [16, 32, 128, 256, 512] {
  for scale in [1, 2] { try render(points: points, scale: scale) }
}
