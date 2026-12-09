using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Linq;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;
using Map=System.Collections.Generic.Dictionary<string,object>;

namespace ComputerUse {
    internal static class StopControl {
        static readonly object gate=new object();
        static long until,visibleUntil;
        static int epoch,active;
        [ThreadStatic] internal static int? Ticket;
        internal static int Epoch {get{lock(gate)return epoch;}}
        static void CheckLocked() {
            CallDeadline.Check();
            if((Ticket.HasValue && Ticket.Value!=epoch) || Stopwatch.GetTimestamp()<until)
                throw new Refused("The user pressed Esc. Stop working in applications and ask the user how to continue.");
        }
        internal static void Check(){lock(gate)CheckLocked();}
        internal static void Wait(int ms) {
            lock(gate){CheckLocked();if(ms>0)Monitor.Wait(gate,ms);CheckLocked();}
        }
        internal static int Begin() {lock(gate){CheckLocked();active++;return epoch;}}
        internal static void End(int started) {
            lock(gate) {if(started!=epoch)return;active--;visibleUntil=Stopwatch.GetTimestamp()+4*Stopwatch.Frequency;}
        }
        internal static bool Escape() {
            lock(gate) {
                long now=Stopwatch.GetTimestamp();
                if(active==0 && now>=visibleUntil)return false;
                epoch++;active=0;visibleUntil=0;until=now+90L*Stopwatch.Frequency;
                Monitor.PulseAll(gate);return true;
            }
        }
    }

    internal sealed class Activity : IDisposable {
        internal readonly string Cursor, Label, App;
        internal readonly int Started;
        internal readonly IntPtr Target;
        internal readonly Point At;
        internal readonly long Id;
        static long next;
        [ThreadStatic] static Activity current;
        readonly Activity previous;
        int finished;

        internal static string CursorName(Map args, string inherited) {
            string s = args.Str("cursor", inherited ?? "Claude");
            if (String.IsNullOrWhiteSpace(s) || s.Trim().Length > 24 || s.Any(Char.IsControl))
                throw new Refused("A cursor name must contain 1 to 24 visible characters.");
            return s.Trim();
        }

        internal Activity(string name, string app, string verb, Point at, IntPtr target = default(IntPtr)) {
            Cursor = name; App = app; Label = verb; At = at; Target = target;
            Id = Interlocked.Increment(ref next);
            Started = StopControl.Begin();
            previous = current;
            current = this;
            DesktopEvents.Post(() => { if (Started == StopControl.Epoch) DesktopEvents.ShowActivity(this); });
            CallDeadline.FinishOnTimeout(Finish);
        }

        internal static void Move(Point point) {
            var a = current;
            if (a != null) DesktopEvents.Post(() => DesktopEvents.MoveIndicator(a, point));
        }

        internal static void Hold(bool down) {
            var a = current;
            if (a != null) DesktopEvents.Post(() => DesktopEvents.HoldIndicator(a, down));
        }

        public void Dispose() {
            current = previous;
            CallDeadline.FinishOnTimeout(null);
            Finish();
        }
        void Finish() {
            if (Interlocked.Exchange(ref finished,1)!=0) return;
            StopControl.End(Started);
            DesktopEvents.Post(() => DesktopEvents.FinishActivity(this));
        }
    }

    internal static partial class DesktopEvents {
        sealed class PointerStatus : IDisposable {
            static readonly double[] LeanTimes = { 0, 0.35, 0.72, 0.88, 1 };
            readonly CursorArt art;
            readonly double born;
            internal readonly HashSet<long> Live = new HashSet<long>();
            internal long Latest;
            internal double Until = Double.PositiveInfinity;
            internal IntPtr Target;
            internal int Pid;
            internal bool Shown;
            PointF from, to;
            double moveStart, travel, angle;
            double arrival = Double.PositiveInfinity, press, wiggle, bob, heldAt, releasedAt;
            string effect;
            bool held;

            internal PointerStatus(string name, double now) {
                art = new CursorArt(name);
                born = now;
                press = wiggle = bob = releasedAt = Double.NegativeInfinity;
            }

            PointF Position(double now) {
                double slide = travel == 0 ? 1 : OverlayPaint.Ease((now - moveStart) / travel, 0.3, 1.25, 0.5, 1);
                return new PointF((float)(from.X + (to.X - from.X)*slide), (float)(from.Y + (to.Y - from.Y)*slide));
            }

            internal void Aim(Activity a, Point frame, double now) {
                var offset = new PointF(a.At.X - frame.X, a.At.Y - frame.Y);
                bool continuing = Target == a.Target;
                from = continuing ? Position(now) : offset;
                to = offset;
                Target = a.Target;
                Pid = Native.Pid(Target);
                float dpi = LayeredWindow.ScaleAt(a.At);
                double dx = (to.X - from.X) / dpi, dy = (to.Y - from.Y) / dpi;
                double distance = Math.Sqrt(dx * dx + dy * dy);
                travel = distance < 2 ? 0 : Math.Min(0.5, Math.Max(0.22, distance / 1600));
                angle = Math.Max(-1, Math.Min(1, dx / 260)) * 0.30;
                moveStart = now;
                effect = a.Label;
                arrival = now + Math.Max(travel, 0.12);
                held = false;
            }

            internal void Follow(Point offset) {
                if (to == offset) return;
                from = to = offset;
                travel = angle = 0;
            }

            internal void Hold(bool down, double now) {
                if (held == down) return;
                held = down;
                if (down) heldAt = now;
                else releasedAt = now;
            }

            double Lean(double now) {
                double t = (now - moveStart) / (travel + 0.25);
                if (t >= 1 || angle == 0) return 0;
                var values = new[] { 0, angle, -angle * 0.35, angle * 0.12, 0 };
                int i = 1;
                while (t > LeanTimes[i]) i++;
                double part = (t - LeanTimes[i - 1]) / (LeanTimes[i] - LeanTimes[i - 1]);
                if (i == 1) part = OverlayPaint.EaseOut(part);
                else if (i == 4) part = OverlayPaint.Ease(part, 0.42, 0, 1, 1);
                else part = OverlayPaint.EaseInOut(part);
                return values[i - 1] + (values[i] - values[i - 1]) * part;
            }

            internal void Frame(double now) {
                Point topLeft;
                Shown=Native.OverlayTarget(Target, Pid, out topLeft);
                if (!Shown) { art.Hide(); return; }
                if (now >= arrival) {
                    switch (effect) {
                        case "app_click": press = arrival; ripples.Add(new ClickRipple(Target, Pid, to, arrival)); break;
                        case "app_type": wiggle = arrival; break;
                        case "app_scroll": bob = arrival; break;
                    }
                    arrival = Double.PositiveInfinity;
                }
                var offset = Position(now);
                var tip = new PointF(topLeft.X + offset.X, topLeft.Y + offset.Y);
                double hold = held ? OverlayPaint.EaseOut((now - heldAt) / 0.105) :
                    1 - OverlayPaint.EaseOut((now - releasedAt) / 0.16);
                art.Frame(Target, tip, now - born, Lean(now), now - press, now - wiggle, now - bob, hold, Fade(now, Until));
            }

            public void Dispose() { art.Dispose(); }
        }

        delegate IntPtr EscProc(int code, IntPtr message, IntPtr data);
        [StructLayout(LayoutKind.Sequential)] struct KeyData { internal uint key, scan, flags, time; internal UIntPtr extra; }
        [DllImport("user32", SetLastError=true)] static extern IntPtr SetWindowsHookEx(int id, EscProc callback, IntPtr module, uint thread);
        [DllImport("user32")] static extern bool UnhookWindowsHookEx(IntPtr hook);
        [DllImport("user32")] static extern IntPtr CallNextHookEx(IntPtr hook, int code, IntPtr message, IntPtr data);
        [DllImport("kernel32", CharSet=CharSet.Unicode)] static extern IntPtr GetModuleHandle(string name);

        static readonly EscProc onKey = ObserveEsc;
        static Control keyPump;
        static ApplicationContext keyLoop;
        static volatile bool stopKeyPump;
        static readonly Dictionary<string, PointerStatus> pointers = new Dictionary<string, PointerStatus>(StringComparer.Ordinal);
        static readonly HashSet<long> live = new HashSet<long>();
        static readonly List<ClickRipple> ripples = new List<ClickRipple>();
        static IndicatorWindow banner;
        static System.Windows.Forms.Timer timer;
        static bool displayFailed;
        static double bannerUntil;
        static Point bannerAt;
        static SizeF bannerSize;
        static float bannerDpi;

        internal static bool Chinese {
            get {
                string language = LayeredWindow.Review ? Environment.GetEnvironmentVariable("CU_VISUAL_LANGUAGE") : null;
                return language == null ? (Native.GetUserDefaultUILanguage() & 0x3ff) == 4 : language == "zh";
            }
        }

        static string Verb(string name, bool zh) {
            switch (name) {
                case "app_state": return zh ? "读取窗口" : "reading window";
                case "app_click": return zh ? "点击" : "clicking";
                case "app_drag": return zh ? "拖动" : "dragging";
                case "app_type": return zh ? "输入文字" : "typing";
                case "app_key": return zh ? "按键" : "pressing a key";
                case "app_scroll": return zh ? "滚动" : "scrolling";
                case "app_paste": return zh ? "粘贴" : "pasting";
                case "app_menu": return zh ? "菜单" : "using a menu";
                case "open_app": return zh ? "打开应用" : "opening an app";
                case "app_select_text": return zh ? "选择文字" : "selecting text";
                case "read_clipboard": return zh ? "读取剪贴板" : "reading clipboard";
                case "write_clipboard": return zh ? "写入剪贴板" : "writing clipboard";
                case "wait": return zh ? "等待" : "waiting";
                default: return zh ? "操作" : "working";
            }
        }

        static partial void StartIndicators() {
            var thread=new Thread(delegate() {
                try {
                    using(var window=new Control()) using(var loop=new ApplicationContext()) {
                        var hwnd=window.Handle;
                        IntPtr keyboard=SetWindowsHookEx(13,onKey,GetModuleHandle(null),0);
                        if(keyboard==IntPtr.Zero)Console.Error.WriteLine("The desktop Esc observer is unavailable.");
                        try {
                            keyLoop=loop;keyPump=window;
                            if(!stopKeyPump)Application.Run(loop);
                        } finally {
                            keyPump=null;
                            if(keyboard!=IntPtr.Zero)UnhookWindowsHookEx(keyboard);
                        }
                    }
                } catch(Exception e) {Console.Error.WriteLine(e.Message);}
            }) {IsBackground=true};
            thread.SetApartmentState(ApartmentState.STA);
            thread.Start();
            timer = new System.Windows.Forms.Timer { Interval = 15 };
            timer.Tick += delegate { PaintSafely(RenderIndicators); };
        }

        static partial void StopIndicators() {
            stopKeyPump=true;
            try {
                var pump=keyPump;
                if(pump!=null)pump.BeginInvoke((Action)(()=>keyLoop.ExitThread()));
            } catch(InvalidOperationException) { }
            if (timer != null) timer.Dispose();
            ClearPointers();
            if (banner != null) banner.Dispose();
        }

        static IntPtr ObserveEsc(int code, IntPtr message, IntPtr data) {
            if (code >= 0 && (message.ToInt32() == 0x100 || message.ToInt32() == 0x104) && Marshal.ReadInt32(data) == 27) {
                var e = (KeyData)Marshal.PtrToStructure(data, typeof(KeyData));
                if (e.extra != WindowInput.OwnInput && StopControl.Escape()) Post(() => PaintSafely(Stopped));
            }
            return CallNextHookEx(IntPtr.Zero, code, message, data);
        }

        static void PaintSafely(Action action) {
            if (displayFailed) return;
            try { action(); }
            catch (Exception error) {
                displayFailed = true;
                Console.Error.WriteLine("Desktop indicators: " + error.Message);
                timer.Stop();
                ClearPointers();
                if (banner != null) banner.Hide();
            }
        }

        static void ClearPointers() {
            foreach (var p in pointers.Values) p.Dispose();
            foreach (var r in ripples) r.Dispose();
            pointers.Clear(); ripples.Clear(); live.Clear();
            TrackIndicatorWindows(false);
        }

        static void ShowBanner(string caption, Color dot, IntPtr target) {
            if (banner == null) banner = new IndicatorWindow("Computer Use status", 2);
            var area = Native.WorkingArea(target);
            bannerDpi = LayeredWindow.ScaleAt(new Point(area.Left + area.Width/2, area.Top + area.Height/2));
            using (var font = OverlayPaint.Font(13, " Medium", caption)) {
                float width = Math.Min(OverlayPaint.Width(caption, font) + 48, area.Width / bannerDpi - 40);
                bannerSize = new SizeF(width, 34);
                bannerAt = new Point(area.Left + (int)((area.Width - width*bannerDpi)/2), area.Top + (int)(10*bannerDpi));
                banner.Present(bannerAt, bannerSize, bannerDpi, 1, delegate(Graphics g) {
                    using (var panel = OverlayPaint.Round(new RectangleF(1, 1, width-2, 32), 16))
                        OverlayPaint.Shape(g, panel, OverlayPaint.Alpha(OverlayPaint.Dark, 0.86), OverlayPaint.Alpha(Color.White, 0.18), 1);
                    OverlayPaint.Dot(g, 16, 13, 8, dot);
                    OverlayPaint.Text(g, caption, font, new RectangleF(32, 0, width-44, 34), Color.White);
                });
            }
            banner.Above(IntPtr.Zero);
            timer.Start();
        }

        internal static void ShowActivity(Activity a) {
            PaintSafely(delegate {
                double now = OverlayPaint.Now;
                live.Add(a.Id);
                bannerUntil = Double.PositiveInfinity;
                PointerStatus pointer;
                pointers.TryGetValue(a.Cursor, out pointer);
                Point frame;
                if (a.Target != IntPtr.Zero && Native.OverlayOrigin(a.Target, out frame)) {
                    if (pointer == null) {
                        pointer = new PointerStatus(a.Cursor, now);
                        pointers.Add(a.Cursor, pointer);
                    }
                    pointer.Aim(a, frame, now);
                    pointer.Latest = a.Id;
                    pointer.Frame(now);
                    TrackIndicatorWindows(pointers.Values.Any(p=>p.Shown));
                }
                if (pointer != null) {
                    pointer.Live.Add(a.Id);
                    pointer.Until = Double.PositiveInfinity;
                }
                bool zh = Chinese;
                string who = a.Cursor == "Claude" ? "Claude" : zh ? "Claude（" + a.Cursor + "）" : "Claude (" + a.Cursor + ")";
                string where = a.App.Length == 0 ? who : zh ? who + " 正在使用「" + a.App + "」" : who + " is using “" + a.App + "”";
                int count = pointers.Count;
                ShowBanner(where + " · " + Verb(a.Label, zh) + (count > 1 ? "   ·   " + count +
                    (zh ? " 个光标在工作" : " cursors working") : "") + "   ·   " + (zh ? "按 Esc 停止" : "Press Esc to stop"), OverlayPaint.Orange,a.Target);
            });
        }

        internal static void MoveIndicator(Activity a, Point point) {
            PointerStatus p;
            Point frame;
            if (a.Label == "app_drag" && pointers.TryGetValue(a.Cursor, out p) && p.Latest == a.Id && p.Live.Contains(a.Id) &&
                Native.OverlayTarget(p.Target, p.Pid, out frame))
                p.Follow(new Point(point.X - frame.X, point.Y - frame.Y));
        }

        internal static void HoldIndicator(Activity a, bool down) {
            PointerStatus p;
            if (pointers.TryGetValue(a.Cursor, out p) && p.Latest == a.Id && p.Live.Contains(a.Id)) p.Hold(down, OverlayPaint.Now);
        }

        internal static void FinishActivity(Activity a) {
            if (!live.Remove(a.Id)) return;
            double until = OverlayPaint.Now + 4;
            if (live.Count == 0) bannerUntil = until;
            PointerStatus p;
            if (pointers.TryGetValue(a.Cursor, out p) && p.Live.Remove(a.Id)) {
                if (p.Latest == a.Id) p.Hold(false, until - 4);
                if (p.Live.Count == 0) p.Until = until;
            }
        }

        static void Stopped() {
            var target=pointers.Values.OrderByDescending(p=>p.Latest).Select(p=>p.Target).FirstOrDefault();
            ClearPointers();
            ShowBanner(Chinese ? "已让 Claude 停止操作" : "Claude was stopped", Color.FromArgb(255, 59, 48),target);
            bannerUntil = OverlayPaint.Now + 2.5;
        }

        static double Fade(double now, double until) { return 1 - OverlayPaint.EaseInOut((now - until) / 0.35); }

        static void RenderIndicators() {
            double now = OverlayPaint.Now;
            foreach (var pair in pointers.ToArray()) {
                if (now >= pair.Value.Until + 0.35) {
                    pair.Value.Dispose();
                    pointers.Remove(pair.Key);
                } else pair.Value.Frame(now);
            }
            TrackIndicatorWindows(pointers.Values.Any(p=>p.Shown));
            for (int i = ripples.Count - 1; i >= 0; i--) {
                var ripple = ripples[i];
                Point topLeft;
                if (now >= ripple.Start + 0.8) {
                    ripple.Dispose();
                    ripples.RemoveAt(i);
                } else if (Native.OverlayTarget(ripple.Target, ripple.Pid, out topLeft)) ripple.Frame(topLeft, now);
                else ripple.Hide();
            }
            if (banner != null && banner.Shown && now >= bannerUntil) {
                if (now >= bannerUntil + 0.35) banner.Hide();
                else banner.Present(bannerAt, bannerSize, bannerDpi, Fade(now, bannerUntil), null);
            }
            if (pointers.Count == 0 && ripples.Count == 0 && (banner == null || !banner.Shown)) timer.Stop();
        }

        static void OnIndicatorWindowEvent(IntPtr hook, uint kind, IntPtr hwnd, int obj, int child, uint thread, uint time) {
            if (obj != 0 || child != 0 || pointers.Count == 0) return;
            // The active timer also handles composition races. A show/location or desktop
            // transition may arrive between frames, so queue an immediate refresh.
            if (hwnd == IntPtr.Zero || Native.GetProp(hwnd, IndicatorWindow.Mark) != IntPtr.Zero) return;
            if (kind != 0x800B || pointers.Values.Any(p => p.Target == hwnd)) RequestIndicatorRefresh();
        }

        static bool refreshPending;
        static void RequestIndicatorRefresh() {
            if (refreshPending || pointers.Count == 0) return;
            refreshPending = true;
            Post(delegate { refreshPending = false; PaintSafely(RenderIndicators); });
        }
    }
}

