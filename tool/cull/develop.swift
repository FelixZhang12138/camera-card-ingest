// 自动初稿：用 macOS 自带的 Core Image 显影 RAW，校准到像素蛋糕的底色，再套个人曲线。
// 每行输入一条 JSON：{"src","out","prev","before","tier","look","strength"}；tier 是 auto / light / std / deep；look 是 auto / fog（去灰）/ night（突出主体）/ plain；strength 默认 1。每张输出一行 JSON。
// 校准矩阵由 40 张本人成片（Sony A7R V）拟合，换相机要重新校准。
import Foundation
import CoreImage
import ImageIO
import Vision

let srgb = CGColorSpace(name: CGColorSpace.sRGB)!
let ctx = CIContext(options: [.cacheIntermediates: false, .workingColorSpace: srgb, .workingFormat: CIFormat.RGBAh])
let M: [[Double]] = [[0.937, 0.088, -0.025], [-0.002, 0.828, 0.174], [-0.080, -0.164, 1.243]]
let tone: [(Double, Double)] = [(0,0),(16,17),(32,32),(48,47),(64,62),(96,90),(128,121),(160,152),(192,187),(224,223),(255,255)]
let tiers: [String: [(Double, Double)]] = [
  "light": [(0,0),(64,50),(180,193),(255,255)],
  "std":   [(0,0),(64,42),(180,193),(255,255)],
  "deep":  [(0,0),(64,32),(180,168),(255,255)]]

func linear(_ p: [(Double, Double)], _ v: Double) -> Double {
  for i in 1..<p.count where v <= p[i].0 { let a = p[i-1], b = p[i]; return a.1 + (b.1-a.1)*(v-a.0)/(b.0-a.0) }
  return p.last!.1
}
/// 自然三次样条，和像素蛋糕的曲线画法一致
func spline(_ p: [(Double, Double)]) -> (Double) -> Double {
  let n = p.count, h = (0..<n-1).map { p[$0+1].0 - p[$0].0 }
  var c = [Double](repeating: 0, count: n), d = c, m = c
  for k in 1..<n-1 {
    let r = 6*((p[k+1].1-p[k].1)/h[k] - (p[k].1-p[k-1].1)/h[k-1]), w = 2*(h[k-1]+h[k]) - h[k-1]*c[k-1]
    c[k] = h[k]/w; d[k] = (r - h[k-1]*d[k-1])/w
  }
  for k in stride(from: n-2, to: 0, by: -1) { m[k] = d[k] - c[k]*m[k+1] }
  return { v in
    let j = min(max((1..<n).first { v <= p[$0].0 } ?? n-1, 1), n-1) - 1, a = p[j+1].0 - v, b = v - p[j].0
    let y = (m[j]*a*a*a + m[j+1]*b*b*b)/(6*h[j]) + (p[j].1/h[j]-m[j]*h[j]/6)*a + (p[j+1].1/h[j]-m[j+1]*h[j]/6)*b
    return min(255, max(0, y))
  }
}
let size = 64
func cube(_ key: String) -> Data {      // "cal" 只校准底色；"light"/"std"/"deep" 只套曲线
  let f: (Double) -> Double = key == "cal" ? { $0 } : spline(tiers[key]!)
  var o = [Float](); o.reserveCapacity(size*size*size*4)
  let g = (0..<size).map { pow(Double($0)/Double(size-1), 2.2) }
  for b in 0..<size { for gg in 0..<size { for r in 0..<size {
    let v = [g[r], g[gg], g[b]], e = [r, gg, b]
    for k in 0..<3 {
      if key == "cal" {
        let x = M[k][0]*v[0] + M[k][1]*v[1] + M[k][2]*v[2]
        o.append(Float(linear(tone, pow(min(1, max(0, x)), 1/2.2)*255)/255))
      } else { o.append(Float(f(Double(e[k])*255/Double(size-1))/255)) }
    }
    o.append(1)
  }}}
  return o.withUnsafeBytes { Data($0) }
}
func applyCube(_ i: CIImage, _ key: String) -> CIImage {
  if cubes[key] == nil { cubes[key] = cube(key) }
  return i.applyingFilter("CIColorCubeWithColorSpace", parameters: ["inputCubeDimension": size, "inputCubeData": cubes[key]!, "inputColorSpace": srgb])
}
var cubes: [String: Data] = [:]
func small(_ i: CIImage, _ px: CGFloat) -> CIImage {
  let s = min(1, px/max(i.extent.width, i.extent.height))
  return i.applyingFilter("CILanczosScaleTransform", parameters: ["inputScale": s, "inputAspectRatio": 1.0])
}
/// 画面亮度的中位数（暗的用轻档，其余用标准档）和很亮部分的占比
func median(_ i: CIImage) -> (Double, Double) {
  let s = small(i, 300), e = s.extent.integral.insetBy(dx: 1, dy: 1), w = Int(e.width), h = Int(e.height)
  var px = [UInt8](repeating: 0, count: w*h*4)
  ctx.render(s, toBitmap: &px, rowBytes: w*4, bounds: e, format: .RGBA8, colorSpace: srgb)
  var hist = [Int](repeating: 0, count: 256)
  for k in stride(from: 0, to: px.count, by: 4) { hist[(299*Int(px[k]) + 587*Int(px[k+1]) + 114*Int(px[k+2]))/1000] += 1 }
  var n = 0
  for v in 0..<256 { n += hist[v]; if n*2 >= w*h { return (Double(v), Double(hist[200...].reduce(0, +))/Double(w*h)) } }
  return (255, 1)
}

// ---------- 场景处理：fog = 阴雨天去灰，night = 夜景突出主体
// 思路：缩小图上算「哪里有雾 / 哪里是主体」，用引导滤波让边缘贴合，再放大到全尺寸逐像素处理。
let metal = """
#include <CoreImage/CoreImage.h>
using namespace metal;
extern "C" { namespace coreimage {
static float lum(float3 c) { return dot(c, float3(0.299, 0.587, 0.114)); }
static float3 satur(float3 c, float k, float warm, float coolcut) {
  float g = lum(c), mx = max(c.r, max(c.g, c.b)), mn = min(c.r, min(c.g, c.b));
  float have = (mx - mn) / max(mx, 0.02);
  float w = smoothstep(0.0, 0.12, c.r - c.b);
  float cool = smoothstep(0.03, 0.25, c.b - c.r);
  float kk = 1.0 + (k + warm * w) * (1.0 - 0.7 * have) - coolcut * cool;
  return g + (c - g) * kk;
}
[[stitchable]] float4 fog(sample_t s, sample_t m1, sample_t m2, float3 A, float4 lv, float4 p) {
  float3 c = s.rgb; float L = lum(c), t = clamp(m1.r * L + m1.g, lv.z, 1.0), base = clamp(m2.r * L + m2.g, 0.0, 1.0);
  float3 J = (c - A) / t + A; float Al = lum(A);
  J = (J - lv.x) * lv.y; float b = ((base - Al) / t + Al - lv.x) * lv.y;
  float l = max(lum(J), 0.004), d = l - b, mid = smoothstep(0.02, 0.2, b) * (1.0 - smoothstep(0.75, 0.95, b));
  J *= clamp((l + p.x * mid * d) / l, 0.6, 1.7);
  J *= 1.0 - p.y * smoothstep(0.55, 0.95, b);
  float l2 = clamp(lum(J), 0.004, 1.0); J *= pow(l2, lv.w) / l2;
  J = satur(max(J, 0.0), p.z, p.w, 0.10);
  return float4(clamp(J, 0.0, 1.0), 1.0);
}
[[stitchable]] float4 night(sample_t s, sample_t soft, sample_t m2, sample_t m3, float4 p, float4 q) {
  float3 c = s.rgb; float L = max(lum(c), 0.002), Ls = lum(soft.rgb), b = clamp(m2.r * L + m2.g, 0.0, 1.0);
  float S = clamp(m3.r * L + m3.g, 0.0, 1.0), W = clamp(m3.b, 0.0, 1.0);
  float top = max(c.r, max(c.g, c.b)), tint = max(soft.r, max(soft.g, soft.b)) / max(Ls, 0.02), hi = smoothstep(0.5, 1.0, b * max(1.0, 0.8 * tint)), sh = 1.0 - smoothstep(0.03, 0.45, b);
  float d = clamp(Ls - b, -0.25, 0.25);                   // 用柔化过的亮度算清晰度：只加结构，不放大噪点
  float ev = -p.x * hi + p.y * sh * S + p.z * S * (1.0 - 0.6 * hi) - p.w * (1.0 - W) * (1.0 - S);
  float keep = smoothstep(0.03, 0.12, b);                 // 最暗处不加清晰度，免得把噪点拉出来
  float n = clamp((L + q.x * max(S, hi) * keep * d) / L, 0.6, 1.9) * exp2(ev), l = top * n;
  if (l > 0.85) n *= (0.85 + 0.15 * (1.0 - exp(-(l - 0.85) / 0.15))) / l;   // 按最亮的那个颜色收高光，红灯蓝灯不溢出
  c *= n;
  c = satur(c, mix(q.z, q.y, S) * (1.0 - 0.6 * hi), 0.12 * S, 0.0);
  return float4(clamp(c, 0.0, 1.0), 1.0);
}
}}
"""
let kernels: [String: CIColorKernel] = {
  var o = [String: CIColorKernel]()
  do { for k in try CIKernel.kernels(withMetalString: metal) { if let c = k as? CIColorKernel { o[c.name] = c } } }
  catch { FileHandle.standardError.write(Data("Metal: \(error)\n".utf8)) }
  return o
}()

struct Plane { var w: Int, h: Int, v: [Float]
  init(_ w: Int, _ h: Int, _ v: [Float]) { self.w = w; self.h = h; self.v = v }
  func map(_ f: (Float) -> Float) -> Plane { Plane(w, h, v.map(f)) }
  func zip(_ o: Plane, _ f: (Float, Float) -> Float) -> Plane { var r = v; for i in 0..<r.count { r[i] = f(v[i], o.v[i]) }; return Plane(w, h, r) }
  func pass(_ r: Int, _ minimum: Bool) -> Plane {       // 横竖各一遍：均值或最小值
    var a = v, o = v
    for dir in 0..<2 {
      let n = dir == 0 ? w : h, m = dir == 0 ? h : w, st = dir == 0 ? 1 : w, row = dir == 0 ? w : 1
      for j in 0..<m {
        let s0 = j*row
        if minimum { for i in 0..<n { var x = Float.greatestFiniteMagnitude; for k in max(0, i-r)...min(n-1, i+r) { x = min(x, a[s0+k*st]) }; o[s0+i*st] = x } }
        else {
          var sum: Float = 0, c: Float = 0
          for k in 0...min(r, n-1) { sum += a[s0+k*st]; c += 1 }
          for i in 0..<n { o[s0+i*st] = sum/c
            if i+r+1 < n { sum += a[s0+(i+r+1)*st]; c += 1 }
            if i-r >= 0 { sum -= a[s0+(i-r)*st]; c -= 1 } }
        }
      }
      a = o
    }
    return Plane(w, h, a)
  }
  func box(_ r: Int) -> Plane { pass(r, false) }
  func pct(_ p: Double) -> Float { let s = v.sorted(); return s[min(s.count-1, Int(Double(s.count)*p))] }
}
/// 快速引导滤波：返回 a、b，全尺寸上 a*亮度+b 就是贴合边缘的结果
func guided(_ I: Plane, _ p: Plane, _ r: Int, _ eps: Float) -> (Plane, Plane) {
  let mI = I.box(r), mp = p.box(r), cII = I.zip(I, *).box(r), cIp = I.zip(p, *).box(r)
  var a = I, b = I
  for i in 0..<a.v.count { a.v[i] = (cIp.v[i] - mI.v[i]*mp.v[i]) / (cII.v[i] - mI.v[i]*mI.v[i] + eps); b.v[i] = mp.v[i] - a.v[i]*mI.v[i] }
  return (a.box(r), b.box(r))
}
func image(_ c: [Plane], _ to: CGRect) -> CIImage {
  let w = c[0].w, h = c[0].h; var d = [Float](repeating: 1, count: w*h*4)
  for k in 0..<c.count { for i in 0..<w*h { d[i*4+k] = c[k].v[i] } }
  let i = CIImage(bitmapData: d.withUnsafeBytes { Data($0) }, bytesPerRow: w*16, size: CGSize(width: w, height: h), format: .RGBAf, colorSpace: nil)
  return i.clampedToExtent().transformed(by: CGAffineTransform(scaleX: to.width/CGFloat(w), y: to.height/CGFloat(h)).concatenating(.init(translationX: to.minX, y: to.minY))).cropped(to: to)
}
func planes(_ i: CIImage, _ px: CGFloat) -> [Plane] {
  let s = small(i, px), e = s.extent.integral.insetBy(dx: 1, dy: 1), w = Int(e.width), h = Int(e.height)
  var d = [Float](repeating: 0, count: w*h*4)
  ctx.render(s, toBitmap: &d, rowBytes: w*16, bounds: e, format: .RGBAf, colorSpace: srgb)
  return (0..<3).map { k in Plane(w, h, (0..<w*h).map { min(1, max(0, d[$0*4+k])) }) }
}
func lum(_ c: [Plane]) -> Plane { var o = c[0]; for i in 0..<o.v.count { o.v[i] = 0.299*c[0].v[i] + 0.587*c[1].v[i] + 0.114*c[2].v[i] }; return o }
func smooth(_ a: Float, _ b: Float, _ x: Float) -> Float { let t = min(1, max(0, (x-a)/(b-a))); return t*t*(3-2*t) }

func fog(_ x: CIImage, _ k: Float) -> (CIImage, [String: Any]) {
  let c = planes(x, 768), L = lum(c), n = L.v.count
  let dark = c[0].zip(c[1], min).zip(c[2], min).pass(7, true)
  // 雾的颜色：最像雾的 1% 像素的平均，往中性灰靠一半，去掉灰蒙的同时保留冷调
  let th = dark.pct(0.99); var A: [Float] = [0, 0, 0], m: Float = 0
  for i in 0..<n where dark.v[i] >= th { for q in 0..<3 { A[q] += c[q].v[i] }; m += 1 }
  A = A.map { max(0.35, $0/m) }; let Al = 0.299*A[0] + 0.587*A[1] + 0.114*A[2]; A = A.map { $0*0.85 + Al*0.15 }
  let near = dark.map { min(1, $0/Al) }
  // 雾有多重：不算天空，看其余部分的暗通道
  let body = (0..<n).filter { L.v[$0] < Al*0.92 }.map { near.v[$0] }.sorted(), haze = body.isEmpty ? 0 : body[body.count/2]
  let w = min(0.9, k * min(0.68, 0.08 + 1.3*haze)), tmin: Float = 0.5
  let t = near.map { max(tmin, 1 - w*$0) }, (ta, tb) = guided(L, t, 24, 0.002), (ba, bb) = guided(L, L, 20, 0.01)
  var J = L
  for i in 0..<n { let tt = min(1, max(tmin, ta.v[i]*L.v[i] + tb.v[i])); J.v[i] = (L.v[i] - Al)/tt + Al }
  let lo = J.pct(0.01), hi = J.pct(0.995), bp = min(0.10, max(0, lo - 0.03))*min(1, k), gain = min(1.18, max(1, 0.93/max(0.3, hi - bp)))
  // 去掉雾之后画面会变暗：雾越重，越把中间调拉回来，免得只剩一片黑
  let mid = max(0.05, (J.pct(0.5) - bp)*gain), lift = 1 - smooth(0.12, 0.35, haze)*(1 - min(1, max(0.68, log(0.37)/log(min(0.9, mid)))))
  let o = kernels["fog"]!.apply(extent: x.extent, arguments: [x, image([ta, tb], x.extent), image([ba, bb], x.extent),
    CIVector(x: CGFloat(A[0]), y: CGFloat(A[1]), z: CGFloat(A[2])), CIVector(x: CGFloat(bp), y: CGFloat(gain), z: CGFloat(tmin), w: CGFloat(lift)),
    CIVector(x: CGFloat(0.55*k), y: CGFloat(min(0.3, (0.05 + 0.36*haze)*k)), z: CGFloat(0.02*k), w: CGFloat(0.38*k))])!
  return (o, ["haze": haze, "bp": bp, "gain": gain])
}
func resized(_ b: CVPixelBuffer, _ w: Int, _ h: Int) -> Plane {
  CVPixelBufferLockBaseAddress(b, .readOnly); defer { CVPixelBufferUnlockBaseAddress(b, .readOnly) }
  let W = CVPixelBufferGetWidth(b), H = CVPixelBufferGetHeight(b), rb = CVPixelBufferGetBytesPerRow(b), p = CVPixelBufferGetBaseAddress(b)!
  let f = CVPixelBufferGetPixelFormatType(b) == kCVPixelFormatType_OneComponent32Float
  func at(_ x: Int, _ y: Int) -> Float { let r = p + min(H-1, y)*rb, q = min(W-1, x); return f ? r.assumingMemoryBound(to: Float.self)[q] : Float(r.assumingMemoryBound(to: UInt8.self)[q])/255 }
  var o = [Float](repeating: 0, count: w*h)
  for y in 0..<h { for x in 0..<w {
    let u = max(0, (Float(x)+0.5)*Float(W)/Float(w)-0.5), v = max(0, (Float(y)+0.5)*Float(H)/Float(h)-0.5), i = Int(u), j = Int(v), a = u-Float(i), c = v-Float(j)
    o[y*w+x] = (at(i,j)*(1-a)+at(i+1,j)*a)*(1-c) + (at(i,j+1)*(1-a)+at(i+1,j+1)*a)*c
  }}
  return Plane(w, h, o)
}
func night(_ x: CIImage, _ k: Float) -> (CIImage, [String: Any]) {
  let c = planes(x, 768), L = lum(c), w = L.w, h = L.h, n = w*h
  let s = small(x, 1024), g = s.transformed(by: .init(translationX: -s.extent.minX, y: -s.extent.minY)).applyingFilter("CIGammaAdjust", parameters: ["inputPower": 0.5])
  let sal = VNGenerateAttentionBasedSaliencyImageRequest(), per = VNGeneratePersonSegmentationRequest(); per.qualityLevel = .accurate; per.outputPixelFormat = kCVPixelFormatType_OneComponent8
  if let cg = ctx.createCGImage(g, from: g.extent.integral, format: .RGBA8, colorSpace: srgb) { try? VNImageRequestHandler(cgImage: cg).perform([sal, per]) }
  var S = Plane(w, h, [Float](repeating: 0, count: n)), area: Float = 0
  if let r = sal.results?.first { S = resized(r.pixelBuffer, w, h); let m = max(0.05, S.v.max()!); S = S.map { smooth(0.12, 0.6, $0/m) } }
  // 被灯照亮的地方才算主体：注意力 × 受光
  let glow = L.box(14), g9 = max(0.08, glow.pct(0.92)); S = S.zip(glow) { $0 * (0.25 + 0.75*smooth(0.12, 0.6, $1/g9)) }
  if let r = per.results?.first { let p = resized(r.pixelBuffer, w, h); area = p.v.reduce(0, +)/Float(n); if area > 0.0015 { S = S.zip(p) { max($0, 0.45*$1) } } }
  // 平滑的天空不算主体，免得楼顶周围亮一圈
  let mu = L.box(8), dev = L.zip(L, *).box(8).zip(mu) { max(0, $0 - $1*$1).squareRoot() }
  S = S.zip(dev) { $0 * smooth(0.006, 0.03, $1) }
  let m = max(0.2, S.pct(0.97)); S = S.map { min(1, $0/m) }.box(9)
  let (sa, sb) = guided(L, S, 22, 0.004), (ba, bb) = guided(L, L, 18, 0.008), wide = S.box(60).box(60)
  let wm = max(0.1, wide.v.max()!), W = wide.zip(S) { max($1, min(1, 1.15*$0/wm)) }
  let kk = CGFloat(k), soft = x.clampedToExtent().applyingFilter("CIGaussianBlur", parameters: ["inputRadius": max(x.extent.width, x.extent.height)/2000]).cropped(to: x.extent)
  let o = kernels["night"]!.apply(extent: x.extent, arguments: [x, soft, image([ba, bb], x.extent), image([sa, sb, W], x.extent),
    CIVector(x: 0.12*kk, y: 0.4*kk, z: 0.7*kk, w: 0.75*kk), CIVector(x: 0.9*kk, y: 0.2*kk, z: -0.28*kk, w: 0)])!
  if ProcessInfo.processInfo.environment["MASK"] != nil { return (image([S, S, S], x.extent), [:]) }
  return (o, ["subject": S.v.reduce(0, +)/Float(n), "person": area])
}
/// 现场有多亮（曝光值）：晚上和很暗的室内低于 7，阴雨天白天一般 9 以上
func sceneEV(_ meta: [CFString: Any]) -> Double? {
  guard let e = meta[kCGImagePropertyExifDictionary] as? [CFString: Any], let f = e[kCGImagePropertyExifFNumber] as? Double, let t = e[kCGImagePropertyExifExposureTime] as? Double,
    let iso = (e[kCGImagePropertyExifISOSpeedRatings] as? [Double])?.first, f > 0, t > 0, iso > 0 else { return nil }
  return log2(f*f/t) - log2(iso/100)
}
struct Bad: Error { let msg: String }
func save(_ i: CIImage, _ path: String, _ props: [CFString: Any], _ q: Double) throws {
  guard let cg = ctx.createCGImage(i, from: i.extent.integral, format: .RGBA8, colorSpace: srgb) else { throw Bad(msg: "渲染失败") }
  let tmp = path + ".partial"
  guard let d = CGImageDestinationCreateWithURL(URL(fileURLWithPath: tmp) as CFURL, "public.jpeg" as CFString, 1, nil) else { throw Bad(msg: "写不了 " + path) }
  var p = props; p[kCGImageDestinationLossyCompressionQuality] = q
  CGImageDestinationAddImage(d, cg, p as CFDictionary)
  guard CGImageDestinationFinalize(d), rename(tmp, path) == 0 else { throw Bad(msg: "写不了 " + path) }
}
func metadata(_ u: URL) -> [CFString: Any] {
  guard let s = CGImageSourceCreateWithURL(u as CFURL, nil), let p = CGImageSourceCopyPropertiesAtIndex(s, 0, nil) as? [CFString: Any] else { return [:] }
  var o: [CFString: Any] = [kCGImagePropertyOrientation: 1]
  // Exif 里不写 ColorSpace，否则系统会省掉色彩配置文件
  for k in [kCGImagePropertyExifDictionary, kCGImagePropertyExifAuxDictionary, kCGImagePropertyGPSDictionary] { if var v = p[k] as? [CFString: Any] { v[kCGImagePropertyExifColorSpace] = nil; o[k] = v } }
  if var t = p[kCGImagePropertyTIFFDictionary] as? [CFString: Any] { t[kCGImagePropertyTIFFOrientation] = 1; o[kCGImagePropertyTIFFDictionary] = t }
  return o
}
func say(_ o: [String: Any]) {
  FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: o) + Data("\n".utf8))
}
while let line = readLine() {
  autoreleasepool {
    guard let j = try? JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: String], let src = j["src"], let out = j["out"] else { return }
    defer { ctx.clearCaches() }            // 不清的话，尺寸相同的下一张有时会拿到上一张的画面
    let t0 = Date(), u = URL(fileURLWithPath: src)
    do {
      guard let f = CIRAWFilter(imageURL: u), let raw = ({ () -> CIImage? in if let q = j["scale"], let v = Float(q) { f.scaleFactor = v }; return f.outputImage })() else { throw Bad(msg: "读不了这个 RAW") }
      let meta = metadata(u), ev = sceneEV(meta), (med, bright) = median(raw)
      let look = ["fog", "night", "plain"].contains(j["look"] ?? "") ? j["look"]! : (ev ?? 9) < 5 || ((ev ?? 9) < 7 && med < 50 && bright < 0.08) ? "night" : "fog"
      let k = Float(j["strength"] ?? "1") ?? 1
      var x = applyCube(raw, "cal"), info: [String: Any] = [:]
      if look == "fog" { (x, info) = fog(x, k) } else if look == "night" { (x, info) = night(x, k) }
      let want = j["tier"] ?? "auto", tier = tiers[want] != nil ? want : (med < 50 ? "light" : "std")
      let img = applyCube(x, tier)
      try save(img, out, meta, Double(j["quality"] ?? "") ?? 1.0)      // 近乎无损，drafts.py 再压到成片档位
      for (k, i) in [("prev", img), ("before", raw)] {
        guard let pv = j[k] else { continue }
        let s = small(i, 1600)
        try save(s.cropped(to: s.extent.insetBy(dx: 1, dy: 1)), pv, [:], 0.85)
      }
      say(["model": ((meta[kCGImagePropertyTIFFDictionary] as? [CFString: Any])?[kCGImagePropertyTIFFModel] as? String) ?? "",
           "src": src, "ok": true, "tier": tier, "look": look, "ev": ev ?? -99, "info": info, "median": med, "bright": bright, "sec": Date().timeIntervalSince(t0)])
    } catch { say(["src": src, "ok": false, "err": (error as? Bad)?.msg ?? "\(error)"]) }
  }
}
