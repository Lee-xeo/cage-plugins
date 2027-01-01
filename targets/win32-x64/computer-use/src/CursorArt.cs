using System;
using System.Drawing;
using System.Drawing.Drawing2D;

namespace ComputerUse {
    internal sealed class IndicatorWindow : LayeredWindow {
        internal const string Mark = "ComputerUse.Indicator";
        internal IndicatorWindow(string title, int kind) : base(title, Mark, kind, true) { }
    }

    internal sealed class CursorArt : IDisposable {
        const int Tip = 18;
        static readonly double[] PressScale = { 1, 0.74, 1.12, 0.96, 1 };
        static readonly double[] PressTimes = { 0, 0.25, 0.55, 0.8, 1 };
        static readonly double[] Wiggle = { 0, 0.14, -0.11, 0.08, -0.05, 0 };
        static readonly double[] Bob = { 0, -7, 4, -2, 0 };
        readonly Font font;
        readonly GraphicsPath arrow = Arrow(), pill;
        readonly RectangleF pillBox;
        readonly string caption;
        readonly SizeF extent;
        readonly IndicatorWindow window;

        internal CursorArt(string name) {
            caption = name.StartsWith("Claude", StringComparison.OrdinalIgnoreCase) ? name : "Claude · " + name;
            font = OverlayPaint.Font(11, " Semibold", caption);
            pillBox = new RectangleF(17, 32, OverlayPaint.Width(caption, font) + 16, (float)Math.Ceiling(font.GetHeight(96)) + 6);
            pill = OverlayPaint.Round(pillBox, pillBox.Height / 2);
            extent = new SizeF(Math.Max(160, Tip + pillBox.Right * 1.2f + 5), 92);
            window = new IndicatorWindow(name, 1);
        }

        static PointF Unit(PointF from, PointF to) {
            double dx = to.X - from.X, dy = to.Y - from.Y, length = Math.Sqrt(dx * dx + dy * dy);
            return new PointF((float)(dx / length), (float)(dy / length));
        }

        static GraphicsPath Arrow() {
            const float k = 2.4f;
            var corners = new[] { new PointF(-0.58f*k, -0.58f*k), new PointF(10.2f*k, 3.7f*k),
                                  new PointF(5.9f*k, 5.9f*k), new PointF(3.7f*k, 10.2f*k) };
            var radii = new[] { 0.6f*k, 1.3f*k, 0.8f*k, 1.3f*k };
            var path = new GraphicsPath();
            for (int i = 0; i < corners.Length; i++) {
                PointF corner = corners[i], incoming = Unit(corners[(i + 3) % 4], corner), outgoing = Unit(corner, corners[(i + 1) % 4]);
                double dot = incoming.X * outgoing.X + incoming.Y * outgoing.Y;
                double cross = incoming.X * outgoing.Y - incoming.Y * outgoing.X;
                double turn = Math.Atan2(cross, dot);
                float radius = radii[i], side = Math.Sign(turn);
                float tangent = (float)(radius * Math.Tan(Math.Abs(turn) / 2));
                var center = new PointF(corner.X - incoming.X*tangent - incoming.Y*radius*side,
                                        corner.Y - incoming.Y*tangent + incoming.X*radius*side);
                double start = Math.Atan2(-incoming.X*side, incoming.Y*side);
                path.AddArc(center.X-radius, center.Y-radius, 2*radius, 2*radius,
                    (float)(start * 180 / Math.PI), (float)(turn * 180 / Math.PI));
            }
            path.CloseFigure();
            return path;
        }

        static double Spring(double elapsed) {
            const double damping = 11, stiffness = 260, mass = 0.7;
            double decay = damping / (2 * mass), frequency = Math.Sqrt(stiffness / mass - decay * decay);
            return 1 - 0.6 * Math.Exp(-decay * elapsed) * (Math.Cos(frequency * elapsed) + decay / frequency * Math.Sin(frequency * elapsed));
        }

        internal void Hide() { window.Hide(); }
        internal void Frame(IntPtr target, PointF tip, double age, double lean, double press, double wiggle, double bob, double hold, double fade) {
            float dpi = LayeredWindow.ScaleAt(Point.Round(tip));
            var origin = Point.Round(new PointF(tip.X - Tip*dpi, tip.Y - Tip*dpi));
            window.Present(origin, extent, dpi, fade, delegate(Graphics g) {
                double pulse = OverlayPaint.EaseOut(age % 1.6 / 1.6);
                Ring(g, Tip, Tip, (float)(13 * (0.45 + 0.90 * pulse)), 1.5f,
                     0.9 * (1 - pulse), 0.22, 0.55);

                double alpha = OverlayPaint.Unit(age / 0.18);
                double scale = Spring(age) * OverlayPaint.Frames(press / 0.42, PressScale, PressTimes) * (1 - 0.26 * hold);
                double swing = lean - OverlayPaint.Frames(wiggle / 0.55, Wiggle);
                double jump = -OverlayPaint.Frames(bob / 0.5, Bob);
                g.TranslateTransform(Tip, Tip + (float)jump);
                g.RotateTransform((float)(swing * 180 / Math.PI));
                g.ScaleTransform((float)scale, (float)scale);
                var gradient = new[] { OverlayPaint.Alpha(OverlayPaint.Light, 0.88 * alpha),
                                       OverlayPaint.Alpha(OverlayPaint.Orange, 0.74 * alpha),
                                       OverlayPaint.Alpha(OverlayPaint.Deep, 0.66 * alpha) };
                // Use a wider brush span so the rounded tip and trailing edge clamp to the gradient ends.
                using (var fill = new LinearGradientBrush(new PointF(-8, -8), new PointF(30, 30), gradient[0], gradient[2]))
                using (var edge = new Pen(OverlayPaint.Alpha(Color.White, 0.92 * alpha), 1.5f) { LineJoin = LineJoin.Round }) {
                    fill.InterpolationColors = new ColorBlend {
                        Colors = new[] { gradient[0], gradient[0], gradient[1], gradient[2], gradient[2] },
                        Positions = new[] { 0f, 8f/38, (8+19.2f*0.55f)/38, (8+19.2f)/38, 1f }
                    };
                    OverlayPaint.Glow(g, arrow, 0.55 * alpha, 5);
                    g.FillPath(fill, arrow);
                    g.DrawPath(edge, arrow);
                }
                using (var fill = new LinearGradientBrush(pillBox, OverlayPaint.Alpha(OverlayPaint.Light, 0.86 * alpha),
                    OverlayPaint.Alpha(OverlayPaint.Orange, 0.78 * alpha), LinearGradientMode.ForwardDiagonal))
                using (var edge = new Pen(OverlayPaint.Alpha(Color.White, 0.7 * alpha), 1)) {
                    OverlayPaint.Glow(g, pill, 0.4 * alpha, 3);
                    g.FillPath(fill, pill);
                    g.DrawPath(edge, pill);
                }
                OverlayPaint.Text(g, caption, font, RectangleF.Inflate(pillBox, -7, 0), OverlayPaint.Alpha(Color.White, alpha), true);
            });
            window.Above(target);
        }

        internal static void Ring(Graphics g, float x, float y, float radius, float width, double alpha, double fill, double edge) {
            var box = new RectangleF(x-radius, y-radius, radius*2, radius*2);
            if (fill > 0) OverlayPaint.Dot(g, box.X, box.Y, box.Width, OverlayPaint.Alpha(OverlayPaint.Orange, fill * alpha));
            using (var stroke = new Pen(OverlayPaint.Alpha(OverlayPaint.Orange, edge * alpha), width)) g.DrawEllipse(stroke, box);
        }

        public void Dispose() { window.Dispose(); pill.Dispose(); arrow.Dispose(); font.Dispose(); }
    }

    internal sealed class ClickRipple : IDisposable {
        static readonly double[] Opacity = { 0, 1, 0 }, Times = { 0, 0.15, 1 };
        readonly IndicatorWindow window = new IndicatorWindow("Computer Use ripple", 3);
        internal readonly IntPtr Target;
        internal readonly int Pid;
        internal readonly PointF Offset;
        internal readonly double Start;

        internal ClickRipple(IntPtr target, int pid, PointF offset, double start) {
            Target = target; Pid = pid; Offset = offset; Start = start;
        }
        internal void Hide() { window.Hide(); }
        internal void Frame(Point topLeft, double now) {
            var tip = new PointF(topLeft.X + Offset.X, topLeft.Y + Offset.Y);
            float dpi = LayeredWindow.ScaleAt(Point.Round(tip));
            var origin = Point.Round(new PointF(tip.X - 32*dpi, tip.Y - 32*dpi));
            window.Present(origin, new SizeF(64, 64), dpi, 1, delegate(Graphics g) {
                for (int i = 0; i < 2; i++) {
                    double t = (now - Start - 0.12 * i) / 0.55;
                    if (t <= 0 || t >= 1) continue;
                    t = OverlayPaint.EaseOut(t);
                    float scale = (float)(0.2 + 0.8 * t);
                    CursorArt.Ring(g, 32, 32, 28 * scale, (i == 0 ? 2.5f : 1.5f) * scale,
                        OverlayPaint.Frames(t, Opacity, Times), i == 0 ? 0.22 : 0, 1);
                }
            });
            window.Above(Target);
        }
        public void Dispose() { window.Dispose(); }
    }
}
