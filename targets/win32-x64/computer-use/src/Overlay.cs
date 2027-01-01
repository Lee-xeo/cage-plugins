using System;
using System.ComponentModel;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.Drawing.Text;
using System.Runtime.InteropServices;
using System.Windows.Forms;

namespace ComputerUse {
    internal class LayeredWindow : NativeWindow, IDisposable {
        const uint StayPut = 0x0013 | 0x0200; // NOMOVE, NOSIZE, NOACTIVATE, NOOWNERZORDER
        internal const uint CaptureExcluded = 0x11;
        internal static readonly bool Review = Environment.GetEnvironmentVariable("CU_VISUAL_REVIEW") == "1";
        static readonly IntPtr Topmost = new IntPtr(-1), Normal = new IntPtr(-2);

        [StructLayout(LayoutKind.Sequential)] struct Blend { internal byte Operation, Flags, Opacity, Alpha; }
        [StructLayout(LayoutKind.Sequential)] struct BitmapInfo {
            internal uint Size;
            internal int Width, Height;
            internal ushort Planes, Bits;
            internal uint Compression, ImageSize;
            internal int XResolution, YResolution;
            internal uint Colors, Important;
        }

        [DllImport("gdi32")] static extern IntPtr CreateCompatibleDC(IntPtr dc);
        [DllImport("gdi32")] static extern bool DeleteDC(IntPtr dc);
        [DllImport("gdi32")] static extern IntPtr CreateDIBSection(IntPtr dc, ref BitmapInfo info, uint usage, out IntPtr bits, IntPtr section, uint offset);
        [DllImport("gdi32")] static extern IntPtr SelectObject(IntPtr dc, IntPtr obj);
        [DllImport("gdi32")] static extern bool DeleteObject(IntPtr obj);
        [DllImport("user32", SetLastError=true)] static extern bool UpdateLayeredWindow(IntPtr h, IntPtr dst,
            ref Point position, ref Size size, IntPtr src, ref Point origin, uint key, ref Blend blend, uint flags);
        [DllImport("user32", SetLastError=true)] static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int w, int height, uint flags);
        [DllImport("user32", EntryPoint="GetWindowLongW")] static extern int WindowStyle(IntPtr h, int index);
        [DllImport("user32")] static extern bool SetWindowDisplayAffinity(IntPtr h, uint affinity);
        [DllImport("user32")] static extern IntPtr MonitorFromPoint(Point point, uint flags);
        [DllImport("shcore")] static extern int GetDpiForMonitor(IntPtr monitor, int type, out uint x, out uint y);

        readonly bool clickThrough;
        IntPtr dc, dib, previousBitmap;
        Bitmap pixels;
        Graphics graphics;
        Size size;
        internal bool Shown { get; private set; }

        internal LayeredWindow(string title, string property, int mark, bool transparent) {
            clickThrough = transparent;
            CreateHandle(new CreateParams {
                Caption = title, Style = unchecked((int)0x80000000),
                ExStyle = 0x00080000 | 0x08000000 | 0x00000080 | (transparent ? 0x20 : 0)
            });
            if (!Native.SetProp(Handle, property, new IntPtr(mark))) {
                DestroyHandle();
                throw new Win32Exception("Could not mark the desktop prompt or indicator.");
            }
            if (!Review) SetWindowDisplayAffinity(Handle, CaptureExcluded);
        }

        internal static float ScaleAt(Point point) {
            int reviewDpi;
            if (Review && Int32.TryParse(Environment.GetEnvironmentVariable("CU_VISUAL_DPI"), out reviewDpi) &&
                (reviewDpi == 96 || reviewDpi == 192)) return reviewDpi / 96f;
            uint x, y;
            try {
                if (GetDpiForMonitor(MonitorFromPoint(point, 2), 0, out x, out y) == 0 && x > 0) return x / 96f;
            } catch (DllNotFoundException) { }
            catch (EntryPointNotFoundException) { }
            return 1;
        }

        void ReleaseSurface() {
            if (graphics != null) { graphics.Dispose(); graphics = null; }
            if (pixels != null) { pixels.Dispose(); pixels = null; }
            if (previousBitmap != IntPtr.Zero && previousBitmap != new IntPtr(-1)) SelectObject(dc, previousBitmap);
            if (dib != IntPtr.Zero) DeleteObject(dib);
            if (dc != IntPtr.Zero) DeleteDC(dc);
            dc = dib = previousBitmap = IntPtr.Zero;
        }

        void Surface(Size extent) {
            if (graphics != null && extent == size) return;
            ReleaseSurface();
            var info = new BitmapInfo { Size = 40, Width = extent.Width, Height = -extent.Height, Planes = 1, Bits = 32 };
            IntPtr bits;
            dc = CreateCompatibleDC(IntPtr.Zero);
            dib = CreateDIBSection(dc, ref info, 0, out bits, IntPtr.Zero, 0);
            if (dc == IntPtr.Zero || dib == IntPtr.Zero || bits == IntPtr.Zero) throw new Win32Exception("Could not allocate a desktop indicator surface.");
            previousBitmap = SelectObject(dc, dib);
            if (previousBitmap == IntPtr.Zero || previousBitmap == new IntPtr(-1)) throw new Win32Exception("Could not select the desktop indicator surface.");
            pixels = new Bitmap(extent.Width, extent.Height, extent.Width * 4, PixelFormat.Format32bppPArgb, bits);
            graphics = Graphics.FromImage(pixels);
            graphics.SmoothingMode = SmoothingMode.AntiAlias;
            graphics.PixelOffsetMode = PixelOffsetMode.HighQuality;
            graphics.TextRenderingHint = TextRenderingHint.AntiAliasGridFit;
            size = extent;
        }

        internal void Present(Point position, SizeF logicalSize, float dpi, double opacity, Action<Graphics> draw) {
            Surface(new Size(Math.Max(1, (int)Math.Ceiling(logicalSize.Width * dpi)),
                             Math.Max(1, (int)Math.Ceiling(logicalSize.Height * dpi))));
            if (draw != null) {
                graphics.ResetTransform();
                graphics.Clear(Color.Transparent);
                graphics.ScaleTransform(dpi, dpi);
                draw(graphics);
                graphics.Flush(FlushIntention.Sync);
            }
            var blend = new Blend { Opacity = (byte)Math.Round(255 * Math.Max(0, Math.Min(1, opacity))), Alpha = 1 };
            Point origin = Point.Empty;
            if (!UpdateLayeredWindow(Handle, IntPtr.Zero, ref position, ref size, dc, ref origin, 0, ref blend, 2))
                throw new Win32Exception(Marshal.GetLastWin32Error());
        }

        static bool IsTopmost(IntPtr h) { return (WindowStyle(h, -20) & 8) != 0; }
        internal void Above(IntPtr target) {
            if (target == IntPtr.Zero) {
                if (!Shown) Place(Topmost);
                return;
            }
            // Keep the same Z-order band as the target. Passing a topmost predecessor
            // for a normal target could promote the indicator out of that band.
            bool top = IsTopmost(target);
            if (top != IsTopmost(Handle)) {
                if (!SetWindowPos(Handle, top ? Topmost : Normal, 0, 0, 0, 0, StayPut))
                    throw new Win32Exception(Marshal.GetLastWin32Error());
            }
            IntPtr previous = Native.GetWindow(target, 3); // GW_HWNDPREV
            // Several cursors and ripples may sit together above the same target.
            for (IntPtr h = previous; h != IntPtr.Zero && Native.GetProp(h, IndicatorWindow.Mark) != IntPtr.Zero;
                 h = Native.GetWindow(h, 3))
                if (h == Handle && Shown) return;
            if (previous == IntPtr.Zero || IsTopmost(previous) != top) previous = top ? Topmost : IntPtr.Zero;
            Place(previous);
        }

        void Place(IntPtr after) {
            if (!SetWindowPos(Handle, after, 0, 0, 0, 0, StayPut | 0x0040))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            Shown = true;
        }

        internal void Hide() {
            if (!Shown) return;
            SetWindowPos(Handle, IntPtr.Zero, 0, 0, 0, 0, StayPut | 0x0084);
            Shown = false;
        }

        protected override void WndProc(ref Message message) {
            if (message.Msg == 0x21) { message.Result = new IntPtr(3); return; } // MA_NOACTIVATE
            if (clickThrough && message.Msg == 0x84) { message.Result = new IntPtr(-1); return; } // HTTRANSPARENT
            base.WndProc(ref message);
        }

        public virtual void Dispose() {
            Shown = false;
            DestroyHandle();
            ReleaseSurface();
        }
    }

    internal static class OverlayPaint {
        internal static readonly Color Orange = Rgb(0.85, 0.47, 0.34);
        internal static readonly Color Light = Rgb(0.96, 0.66, 0.40);
        internal static readonly Color Deep = Rgb(0.74, 0.36, 0.22);
        internal static readonly Color Dark = Rgb(0.1, 0.1, 0.1);
        static Color Rgb(double r, double g, double b) {
            return Color.FromArgb((int)Math.Round(r * 255), (int)Math.Round(g * 255), (int)Math.Round(b * 255));
        }
        internal static Color Alpha(Color color, double amount) { return Color.FromArgb((int)Math.Round(255 * amount), color); }

        internal static Font Font(float size, string weight = "", string text = null) {
            bool chinese = DesktopEvents.Chinese;
            if (!chinese && text != null) {
                foreach (char c in text) {
                    if ((c >= 0x3400 && c <= 0x9fff) || (c >= 0xf900 && c <= 0xfaff)) {
                        chinese = true;
                        break;
                    }
                }
            }
            // YaHei UI has regular and bold faces. Use regular for the 13-pixel
            // banner and bold where the Segoe UI layout uses semibold.
            if (chinese) return new Font("Microsoft YaHei UI", size,
                weight == " Semibold" ? FontStyle.Bold : FontStyle.Regular, GraphicsUnit.Pixel);
            return new Font("Segoe UI" + weight, size, FontStyle.Regular, GraphicsUnit.Pixel);
        }

        internal static float Width(string text, Font font) {
            using (var image = new Bitmap(1, 1))
            using (var g = Graphics.FromImage(image))
                return (float)Math.Ceiling(g.MeasureString(text, font, PointF.Empty, StringFormat.GenericTypographic).Width);
        }

        internal static float TextHeight(string text, Font font, float width) {
            using (var image = new Bitmap(1, 1))
            using (var g = Graphics.FromImage(image))
                return (float)Math.Ceiling(g.MeasureString(text, font, new SizeF(width, 1000), StringFormat.GenericTypographic).Height) + 3;
        }

        internal static GraphicsPath Round(RectangleF box, float radius) {
            var path = new GraphicsPath();
            float d = 2 * radius;
            path.AddArc(box.Left, box.Top, d, d, 180, 90);
            path.AddArc(box.Right-d, box.Top, d, d, 270, 90);
            path.AddArc(box.Right-d, box.Bottom-d, d, d, 0, 90);
            path.AddArc(box.Left, box.Bottom-d, d, d, 90, 90);
            path.CloseFigure();
            return path;
        }

        internal static void Shape(Graphics g, GraphicsPath shape, Color fill, Color edge, float width) {
            using (var brush = new SolidBrush(fill)) g.FillPath(brush, shape);
            using (var pen = new Pen(edge, width) { LineJoin = LineJoin.Round }) g.DrawPath(pen, shape);
        }

        internal static void Glow(Graphics g, GraphicsPath path, double opacity, float radius) {
            for (int i = 3; i > 0; i--)
                using (var pen = new Pen(Alpha(Orange, opacity * (4 - i) * 0.12), 2 * radius * i / 3) { LineJoin = LineJoin.Round })
                    g.DrawPath(pen, path);
        }

        internal static void Dot(Graphics g, float x, float y, float diameter, Color color) {
            using (var brush = new SolidBrush(color)) g.FillEllipse(brush, x, y, diameter, diameter);
        }

        internal static void Text(Graphics g, string text, Font font, RectangleF box, Color color, bool center = false, bool wrap = false) {
            using (var brush = new SolidBrush(color))
            using (var format = new StringFormat(StringFormat.GenericTypographic) {
                Alignment = center ? StringAlignment.Center : StringAlignment.Near,
                LineAlignment = wrap ? StringAlignment.Near : StringAlignment.Center,
                Trimming = StringTrimming.EllipsisCharacter
            }) {
                if (!wrap) format.FormatFlags |= StringFormatFlags.NoWrap;
                g.DrawString(text, font, brush, box, format);
            }
        }

        internal static double Now { get { return (double)System.Diagnostics.Stopwatch.GetTimestamp() / System.Diagnostics.Stopwatch.Frequency; } }
        internal static double Unit(double t) { return Math.Max(0, Math.Min(1, t)); }
        static double Cubic(double t, double a, double b) {
            double s = 1 - t;
            return 3 * s * s * t * a + 3 * s * t * t * b + t * t * t;
        }
        internal static double Ease(double t, double x1, double y1, double x2, double y2) {
            if (t <= 0 || t >= 1) return Unit(t);
            double lo = 0, hi = 1;
            for (int i = 0; i < 12; i++) {
                double mid = (lo + hi) / 2;
                if (Cubic(mid, x1, x2) < t) lo = mid; else hi = mid;
            }
            return Cubic((lo + hi) / 2, y1, y2);
        }
        internal static double EaseOut(double t) { return Ease(t, 0, 0, 0.58, 1); }
        internal static double EaseInOut(double t) { return Ease(t, 0.42, 0, 0.58, 1); }

        internal static double Frames(double t, double[] values, double[] keys = null) {
            t = Unit(t);
            int last = values.Length - 1;
            for (int i = 1; i <= last; i++) {
                double right = keys == null ? (double)i / last : keys[i];
                if (t > right) continue;
                double left = keys == null ? (double)(i - 1) / last : keys[i - 1];
                return values[i - 1] + (values[i] - values[i - 1]) * ((t - left) / (right - left));
            }
            return values[last];
        }
    }
}
