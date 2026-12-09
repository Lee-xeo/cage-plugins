using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;
using Timer = System.Windows.Forms.Timer;

namespace ComputerUse {
    internal enum ConsentAnswer { None, Deny, Hour, Always }

    internal sealed class PhysicalClicks {
        int down = -1;
        internal int Pressed { get { return down; } }
        internal ConsentAnswer Observe(bool pressed, int hit, uint flags) {
            // LLMHF_INJECTED and LLMHF_LOWER_IL_INJECTED both break the gesture.
            if ((flags & 3) != 0) { down = -1; return ConsentAnswer.None; }
            if (pressed) { down = hit; return ConsentAnswer.None; }
            int started = down; down = -1;
            return started >= 0 && started == hit ? (ConsentAnswer)(hit + 1) : ConsentAnswer.None;
        }
    }

    internal sealed class ConsentDialog : LayeredWindow {
        const int Refresh = 0x8001, End = 0x8002;
        static readonly double[] Shake = { 0, -6, 6, -4, 4, 0 };
        const float PanelWidth = 400, NoteWidth = PanelWidth - 36;
        [StructLayout(LayoutKind.Sequential)] struct MouseData { internal Point point; internal uint data, flags, time; internal UIntPtr extra; }
        [StructLayout(LayoutKind.Sequential)] struct KeyData { internal uint key, scan, flags, time; internal UIntPtr extra; }
        delegate IntPtr Hook(int code, IntPtr msg, IntPtr info);
        [DllImport("user32", SetLastError=true)] static extern IntPtr SetWindowsHookEx(int kind, Hook proc, IntPtr module, uint threadId);
        [DllImport("user32")] static extern bool UnhookWindowsHookEx(IntPtr hook);
        [DllImport("user32")] static extern IntPtr CallNextHookEx(IntPtr hook, int code, IntPtr msg, IntPtr info);
        [DllImport("kernel32", CharSet=CharSet.Unicode)] static extern IntPtr GetModuleHandle(string name);
        [DllImport("user32")] static extern IntPtr WindowFromPoint(Point p);
        [DllImport("user32", EntryPoint="PostMessageW")] static extern bool PostMessage(IntPtr h, uint message, IntPtr w, IntPtr l);

        readonly Hook mouseProc, keyProc;
        readonly Timer timeout = new Timer { Interval = 120000 }, animation = new Timer { Interval = 15 };
        readonly ApplicationContext loop;
        readonly Font titleFont, noteFont, identityFont, buttonFont;
        readonly string title, note, identity;
        readonly string[] labels;
        readonly RectangleF[] buttons = new RectangleF[3];
        readonly RectangleF noteBox, identityBox;
        readonly SizeF extent;
        readonly Point origin;
        readonly float dpi;
        readonly PhysicalClicks clicks = new PhysicalClicks();
        IntPtr mouse, key;
        double shakeAt = Double.NegativeInfinity;
        bool finished;
        ConsentAnswer answer;

        ConsentDialog(string app, string identity, IntPtr target, ApplicationContext context)
            : base("Computer Use", Protection.ConsentMark, 1, false) {
            loop = context;
            bool zh = DesktopEvents.Chinese;
            title = zh ? "Claude 想要操作「" + app + "」" : "Claude wants to use “" + app + "”";
            note = zh ? "允许后它能读取这个应用的窗口并在里面点击、输入。\n选择记在 app-grants.json 里，可随时修改。" :
                "It can read this app's windows and click and type in them.\nYour choice is saved in app-grants.json. Edit it any time.";
            titleFont = OverlayPaint.Font(14, " Semibold", title);
            noteFont = OverlayPaint.Font(11);
            identity = Tools.OneLine(identity);
            identityFont = OverlayPaint.Font(11, text: identity);
            buttonFont = OverlayPaint.Font(12.5f, " Semibold");
            this.identity = MiddleEllipsis(identity, identityFont);
            noteBox = new RectangleF(18, 42, NoteWidth, OverlayPaint.TextHeight(note, noteFont, NoteWidth));
            float contentBottom = noteBox.Bottom;
            if (this.identity.Length > 0) {
                identityBox = new RectangleF(18, contentBottom + 3, NoteWidth, OverlayPaint.TextHeight(this.identity, identityFont, NoteWidth));
                contentBottom = identityBox.Bottom;
            }
            float buttonTop = contentBottom + 8;
            extent = new SizeF(PanelWidth, buttonTop + 28 + 14);
            labels = zh ? new[] { "不允许", "允许 1 小时", "始终允许" } :
                new[] { "Don't allow", "Allow for 1 hour", "Always allow" };
            float right = 384;
            for (int i = labels.Length - 1; i >= 0; i--) {
                float width = Math.Max(OverlayPaint.Width(labels[i], buttonFont) + 28, 80);
                right -= width;
                buttons[i] = new RectangleF(right, buttonTop, width, 28);
                right -= 8;
            }
            var area = Native.WorkingArea(target);
            dpi = ScaleAt(new Point(area.Left + area.Width/2, area.Top + area.Height/2));
            origin = new Point(area.Left + (int)((area.Width - extent.Width*dpi)/2), area.Top + (int)(64*dpi));
            mouseProc = MouseEvent;
            keyProc = KeyEvent;
            timeout.Tick += delegate { Complete(ConsentAnswer.None); };
            animation.Tick += delegate { Draw(); };
        }

        static string MiddleEllipsis(string text, Font font) {
            if (OverlayPaint.Width(text, font) <= NoteWidth) return text;
            int[] glyphs = StringInfo.ParseCombiningCharacters(text);
            int low = 0, high = glyphs.Length - 1;
            string clipped = "…";
            while (low <= high) {
                int keep = (low + high) / 2;
                int left = keep / 2, right = keep - left;
                string candidate = text.Substring(0, glyphs[left]) + "…" +
                    (right == 0 ? "" : text.Substring(glyphs[glyphs.Length - right]));
                if (OverlayPaint.Width(candidate, font) <= NoteWidth) {
                    clipped = candidate;
                    low = keep + 1;
                } else high = keep - 1;
            }
            return clipped;
        }

        bool Open() {
            IntPtr module = GetModuleHandle(null);
            mouse = SetWindowsHookEx(14, mouseProc, module, 0);
            key = SetWindowsHookEx(13, keyProc, module, 0);
            if (mouse == IntPtr.Zero || key == IntPtr.Zero) return false;
            Draw();
            timeout.Start();
            return true;
        }

        void Draw() {
            double age = OverlayPaint.Now - shakeAt;
            Point position = origin;
            position.X += (int)Math.Round(dpi * OverlayPaint.Frames(age / 0.3, Shake));
            if (age >= 0.3) animation.Stop();
            Present(position, extent, dpi, 1, delegate(Graphics g) {
                using (var panel = OverlayPaint.Round(new RectangleF(0.5f, 0.5f, extent.Width-1, extent.Height-1), 14))
                    OverlayPaint.Shape(g, panel, OverlayPaint.Alpha(OverlayPaint.Dark, 0.94), OverlayPaint.Alpha(OverlayPaint.Orange, 0.7), 1);
                OverlayPaint.Dot(g, 18, 21, 10, OverlayPaint.Orange);
                OverlayPaint.Text(g, title, titleFont, new RectangleF(36, 17, 348, 20), Color.White);
                Color muted = Color.FromArgb(191, 191, 191);
                OverlayPaint.Text(g, note, noteFont, noteBox, muted, wrap: true);
                if (identity.Length > 0) OverlayPaint.Text(g, identity, identityFont, identityBox, Color.FromArgb(169, 169, 169));
                for (int i = 0; i < buttons.Length; i++) {
                    bool filled = i == 2, pressed = i == clicks.Pressed;
                    Color fill = filled ? (pressed ? Color.FromArgb(174, 96, 70) : OverlayPaint.Orange) :
                        OverlayPaint.Alpha(Color.White, pressed ? 0.28 : 0.10);
                    using (var path = OverlayPaint.Round(buttons[i], 8)) {
                        if (filled) using (var brush = new SolidBrush(fill)) g.FillPath(brush, path);
                        else OverlayPaint.Shape(g, path, fill, OverlayPaint.Alpha(Color.White, 0.35), 1);
                    }
                    var label = buttons[i];
                    label.Y += 1;
                    OverlayPaint.Text(g, labels[i], buttonFont, label, Color.White, true);
                }
            });
            Above(IntPtr.Zero);
        }

        int ButtonAt(Point screen) {
            if (WindowFromPoint(screen) != Handle) return -1;
            double age = OverlayPaint.Now - shakeAt;
            float x = (screen.X - origin.X) / dpi - (float)OverlayPaint.Frames(age / 0.3, Shake);
            float y = (screen.Y - origin.Y) / dpi;
            return Array.FindIndex(buttons, box => box.Contains(x, y));
        }

        void Repaint(bool shake) {
            if (shake) shakeAt = OverlayPaint.Now;
            PostMessage(Handle, Refresh, IntPtr.Zero, IntPtr.Zero);
        }

        IntPtr MouseEvent(int code, IntPtr msg, IntPtr info) {
            try {
                if (code >= 0 && !finished && (msg.ToInt32() == 0x201 || msg.ToInt32() == 0x202)) {
                    var data = (MouseData)Marshal.PtrToStructure(info, typeof(MouseData));
                    int hit = ButtonAt(data.point), previous = clicks.Pressed;
                    bool pressed = msg.ToInt32() == 0x201;
                    var choice = clicks.Observe(pressed, hit, data.flags);
                    if (choice != ConsentAnswer.None) Complete(choice);
                    else if ((data.flags & 3) != 0 && !pressed && hit >= 0) Repaint(true);
                    else if (previous != clicks.Pressed) Repaint(false);
                }
            } catch (Exception) { clicks.Observe(false, -1, 1); }
            return CallNextHookEx(IntPtr.Zero, code, msg, info);
        }

        IntPtr KeyEvent(int code, IntPtr msg, IntPtr info) {
            if (code >= 0 && msg.ToInt32() == 0x100 && Marshal.ReadInt32(info) == 27) {
                var data = (KeyData)Marshal.PtrToStructure(info, typeof(KeyData));
                if (data.extra != WindowInput.OwnInput) Complete(ConsentAnswer.None);
            }
            return CallNextHookEx(IntPtr.Zero, code, msg, info);
        }

        protected override void WndProc(ref Message message) {
            if (message.Msg == 0x0010) { Complete(ConsentAnswer.None); return; } // WM_CLOSE
            if (message.Msg == End) { loop.ExitThread(); return; }
            if (message.Msg == Refresh && !finished) {
                Draw();
                if (OverlayPaint.Now - shakeAt < 0.3) animation.Start();
                return;
            }
            if (message.Msg == 0x0202 && !finished) {
                // Posted mouse messages bypass the hook. They can show feedback but cannot select.
                int position = unchecked((int)message.LParam.ToInt64());
                float x = (short)(position & 0xffff) / dpi, y = (short)(position >> 16) / dpi;
                if (Array.Exists(buttons, box => box.Contains(x, y)) && OverlayPaint.Now - shakeAt >= 0.3) Repaint(true);
                return;
            }
            base.WndProc(ref message);
        }

        void Complete(ConsentAnswer result) {
            if (finished) return;
            finished = true;
            answer = result;
            PostMessage(Handle, End, IntPtr.Zero, IntPtr.Zero);
        }

        public override void Dispose() {
            if (mouse != IntPtr.Zero) UnhookWindowsHookEx(mouse);
            if (key != IntPtr.Zero) UnhookWindowsHookEx(key);
            animation.Dispose(); timeout.Dispose();
            titleFont.Dispose(); noteFont.Dispose(); identityFont.Dispose(); buttonFont.Dispose();
            base.Dispose();
        }

        internal static ConsentAnswer Ask(string name, string id, IntPtr target) {
            ConsentAnswer result = ConsentAnswer.None;
            var thread = new Thread(delegate() {
                try {
                    Native.Dpi();
                    using (var loop = new ApplicationContext())
                    using (var dialog = new ConsentDialog(name, id, target, loop)) {
                        if (dialog.Open()) Application.Run(loop);
                        result = dialog.answer;
                    }
                } catch (Exception e) { Console.Error.WriteLine(e.Message); }
            });
            thread.IsBackground = true;
            thread.SetApartmentState(ApartmentState.STA);
            thread.Start();
            thread.Join();
            return result;
        }
    }
}

