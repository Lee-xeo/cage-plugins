using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;

namespace ComputerUse {
    internal static partial class Native {
        internal delegate bool EnumProc(IntPtr h, IntPtr data);
        [DllImport("user32")] static extern bool EnumWindows(EnumProc proc, IntPtr data);
        [DllImport("user32")] static extern bool EnumChildWindows(IntPtr h, EnumProc proc, IntPtr data);
        [DllImport("user32")] internal static extern IntPtr GetForegroundWindow();
        [DllImport("user32")] internal static extern IntPtr GetAncestor(IntPtr h,uint kind);
        [DllImport("user32")] internal static extern IntPtr GetWindow(IntPtr h,uint kind);
        [DllImport("user32",EntryPoint="GetWindowLongW")] static extern uint WindowStyle(IntPtr h,int index);
        [DllImport("user32")] internal static extern bool IsWindow(IntPtr h);
        [DllImport("user32")] internal static extern bool IsIconic(IntPtr h);
        [DllImport("user32")] internal static extern bool IsWindowVisible(IntPtr h);
        [DllImport("user32", CharSet=CharSet.Unicode)] static extern int GetWindowText(IntPtr h, StringBuilder buf, int size);
        [DllImport("user32", CharSet=CharSet.Unicode)] static extern int GetClassName(IntPtr h, StringBuilder buf, int size);
        [DllImport("user32")] internal static extern uint GetWindowThreadProcessId(IntPtr h, out int pid);
        [DllImport("kernel32")] static extern IntPtr OpenProcess(int access, bool inherit, int pid);
        [DllImport("kernel32")] internal static extern bool CloseHandle(IntPtr h);
        [DllImport("kernel32", CharSet=CharSet.Unicode)] static extern bool QueryFullProcessImageName(IntPtr h, int flags, StringBuilder buf, ref int size);
        [DllImport("kernel32", CharSet=CharSet.Unicode)] static extern int GetApplicationUserModelId(IntPtr h, ref int len, StringBuilder buf);
        [DllImport("kernel32")] static extern bool GetProcessTimes(IntPtr h, out long start, out long end, out long kernel, out long user);
        [DllImport("dwmapi")] static extern int DwmGetWindowAttribute(IntPtr h, int attr, out int value, int size);
        [DllImport("user32")] static extern bool SetProcessDpiAwarenessContext(IntPtr context);
        [DllImport("user32")] static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
        [DllImport("user32")] static extern bool PrintWindow(IntPtr h, IntPtr dc, uint flags);
        [StructLayout(LayoutKind.Sequential)] internal struct Rect { internal int L,T,R,B; }
        [DllImport("user32")] static extern bool GetWindowRect(IntPtr hwnd, out Rect r);
        [DllImport("user32")] static extern IntPtr MonitorFromWindow(IntPtr hwnd, uint flags);
        [DllImport("user32",EntryPoint="SendMessageTimeoutW")] static extern IntPtr SendWindowProbe(IntPtr hwnd,uint msg,IntPtr w,IntPtr l,uint flags,uint timeout,out UIntPtr result);
        [StructLayout(LayoutKind.Sequential)] struct CursorInfo {internal int Size,Flags;internal IntPtr Cursor;internal Point Position;}
        [DllImport("user32")] static extern bool GetCursorInfo(ref CursorInfo value);
        [DllImport("user32")] static extern IntPtr WindowFromPoint(Point point);
        [DllImport("user32",EntryPoint="LoadCursorW")] static extern IntPtr LoadSystemCursor(IntPtr module,IntPtr id);
        static readonly Lazy<IntPtr> waitCursor=new Lazy<IntPtr>(()=>LoadSystemCursor(IntPtr.Zero,new IntPtr(32514)));
        static readonly Lazy<IntPtr> startingCursor=new Lazy<IntPtr>(()=>LoadSystemCursor(IntPtr.Zero,new IntPtr(32650)));

        internal static bool WindowReady(IntPtr hwnd,uint milliseconds) {
            UIntPtr result;
            return SendWindowProbe(hwnd,0,IntPtr.Zero,IntPtr.Zero,3,milliseconds,out result)!=IntPtr.Zero;
        }
        internal static bool BusyCursor(IntPtr hwnd) {
            var info=new CursorInfo {Size=Marshal.SizeOf(typeof(CursorInfo))};
            return GetCursorInfo(ref info) && (info.Flags&1)!=0 && info.Cursor!=IntPtr.Zero &&
                (info.Cursor==waitCursor.Value || info.Cursor==startingCursor.Value) &&
                GetAncestor(WindowFromPoint(info.Position),2)==hwnd;
        }

        internal static void Dpi() {
            SetProcessDpiAwarenessContext(new IntPtr(-4));
            SetThreadDpiAwarenessContext(new IntPtr(-4));
        }
        internal static Rectangle Frame(IntPtr h) {
            Rect r;
            if (!GetWindowRect(h,out r)) throw new Refused("The window has closed.");
            return Rectangle.FromLTRB(r.L,r.T,r.R,r.B);
        }
        internal static Rectangle WorkingArea(IntPtr h) {
            return (h==IntPtr.Zero ? System.Windows.Forms.Screen.PrimaryScreen : System.Windows.Forms.Screen.FromHandle(h)).WorkingArea;
        }
        internal static bool OverlayTarget(IntPtr h, int pid, out Point origin) {
            origin = Point.Empty;
            if (pid == 0 || !IsWindowVisible(h) || IsIconic(h) || Pid(h) != pid) return false;
            int cloaked;
            if (DwmGetWindowAttribute(h, 14, out cloaked, 4) == 0 && cloaked != 0) return false;
            return MonitorFromWindow(h, 0) != IntPtr.Zero && OverlayOrigin(h, out origin);
        }
        internal static bool OverlayOrigin(IntPtr h, out Point origin) {
            origin = Point.Empty;
            Rect frame;
            if (!GetWindowRect(h, out frame)) return false;
            origin = new Point(frame.L, frame.T);
            return true;
        }
        internal static string Title(IntPtr h) {
            var buffer = new StringBuilder(2048); GetWindowText(h,buffer,buffer.Capacity); return buffer.ToString();
        }
        internal static string Class(IntPtr h) {
            var buffer = new StringBuilder(256); GetClassName(h,buffer,buffer.Capacity); return buffer.ToString();
        }
        internal static List<IntPtr> Handles(IntPtr parent) {
            var list = new List<IntPtr>();
            EnumProc add = delegate(IntPtr h, IntPtr data) { list.Add(h); return true; };
            if (parent == IntPtr.Zero) EnumWindows(add,IntPtr.Zero); else EnumChildWindows(parent,add,IntPtr.Zero);
            return list;
        }
        internal static int Pid(IntPtr h) { int p; GetWindowThreadProcessId(h,out p); return p; }
        internal static App Identify(int pid) {
            IntPtr process = OpenProcess(0x1000,false,pid);
            if (process == IntPtr.Zero) return null;
            try {
                var path = new StringBuilder(32768); int n = path.Capacity;
                long start,end,k,u;
                if (!QueryFullProcessImageName(process,0,path,ref n) || !GetProcessTimes(process,out start,out end,out k,out u)) return null;
                var id = new StringBuilder(512); n = id.Capacity;
                return new App { Pid=pid, Start=start, Path=path.ToString(),
                    Id=GetApplicationUserModelId(process,ref n,id)==0 ? id.ToString() : "" };
            } finally { CloseHandle(process); }
        }
        internal static App Owner(IntPtr h, Dictionary<int,App> cache = null) {
            cache = cache ?? new Dictionary<int,App>();
            Func<int,App> lookup = delegate(int p) {
                App a;
                if (!cache.TryGetValue(p,out a)) cache[p] = a = Identify(p);
                return a;
            };
            var host = lookup(Pid(h));
            if (host == null || !host.Exe.Equals("ApplicationFrameHost.exe",StringComparison.OrdinalIgnoreCase)) return host;
            return Handles(h).Select(w=>lookup(Pid(w))).FirstOrDefault(a=>a!=null && a.Pid!=host.Pid && a.Id.Length>0);
        }
        internal static List<App> Running(bool all) {
            var cache = new Dictionary<int,App>();
            var apps = new List<App>();
            var front = GetForegroundWindow();
            foreach (var h in Handles(IntPtr.Zero).OrderByDescending(w=>w==front)) {
                string cls=Class(h);
                if (cls=="Progman" || cls=="WorkerW" || cls.StartsWith("Shell_TrayWnd") || cls=="Shell_SecondaryTrayWnd") continue;
                int hidden;
                bool visible=IsWindowVisible(h) && !(DwmGetWindowAttribute(h,14,out hidden,4)==0 && hidden!=0);
                if(!all && !visible)continue;
                bool untitled=Title(h).Length==0;
                bool popup=visible && untitled && (GetWindow(h,4)!=IntPtr.Zero || cls=="#32768" || cls=="ComboLBox" ||
                    (WindowStyle(h,-16)&0x80000000)!=0 && (WindowStyle(h,-20)&0x80)!=0);
                if(!all && untitled && !popup)continue;
                var app=Owner(h,cache);
                if (app==null) continue;
                if (app.Windows.Count==0) apps.Add(app);
                app.Windows.Add(h);
                if(popup)app.Popups.Add(h);
            }
            foreach(var app in apps.Where(a=>a.Popups.Count>0)) {
                var ordered=app.Windows.OrderBy(h=>app.Popups.Contains(h)).ToArray();
                app.Windows.Clear();app.Windows.AddRange(ordered);
            }
            return apps;
        }
        internal static Size PictureSize(Rectangle r) {
            return PictureSize(Math.Max(1,r.Width),Math.Max(1,r.Height));
        }
        static bool FitsPicture(int width,int height) {
            double columns=Math.Ceiling(width/28.0),rows=Math.Ceiling(height/28.0);
            return columns*28<=1568 && rows*28<=1568 && columns*rows<=1568;
        }
        static Size PictureSize(int width,int height) {
            if(FitsPicture(width,height))return new Size(width,height);
            if(height>width) {
                var turned=PictureSize(height,width);
                return new Size(turned.Height,turned.Width);
            }
            double aspect=(double)width/height;
            int lo=1,hi=width;
            while(lo+1<hi) {
                int mid=lo+(hi-lo)/2;
                if(FitsPicture(mid,Math.Max((int)Math.Round(mid/aspect),1)))lo=mid;
                else hi=mid;
            }
            return new Size(lo,Math.Max((int)Math.Round(lo/aspect),1));
        }
        static readonly ImageCodecInfo jpegEncoder=ImageCodecInfo.GetImageEncoders().First(e=>e.FormatID==ImageFormat.Jpeg.Guid);
        static void EncodePicture(Bitmap bitmap,Stream output) {
            using(var encoderParams=new EncoderParameters(1)) {
                encoderParams.Param[0]=new EncoderParameter(System.Drawing.Imaging.Encoder.Quality,80L);
                bitmap.Save(output,jpegEncoder,encoderParams);
            }
        }
        internal static byte[] Capture(IntPtr h, Rectangle r) {
            if (IsIconic(h) || !IsWindowVisible(h)) throw new Refused("The window is minimized or hidden.");
            if (r.Width<1 || r.Height<1 || (long)r.Width*r.Height>32000000) throw new Refused("Unsupported window dimensions.");
            using (var original=new Bitmap(r.Width,r.Height,PixelFormat.Format24bppRgb)) {
                using (var g=Graphics.FromImage(original)) {
                    IntPtr dc=g.GetHdc();
                    try { if (!PrintWindow(h,dc,2)) throw new Refused("PrintWindow did not return a picture."); }
                    finally { g.ReleaseHdc(dc); }
                }
                var size=PictureSize(r);
                using (var output=new MemoryStream()) {
                    if (size==original.Size) EncodePicture(original,output);
                    else using (var small=new Bitmap(size.Width,size.Height,PixelFormat.Format24bppRgb)) {
                        using (var g=Graphics.FromImage(small)) {
                            g.InterpolationMode=InterpolationMode.HighQualityBicubic;
                            g.DrawImage(original,new Rectangle(Point.Empty,size));
                        }
                        EncodePicture(small,output);
                    }
                    return output.ToArray();
                }
            }
        }
    }

    internal sealed class App {
        internal int Pid;
        internal long Start;
        internal string Path, Id;
        string displayName;
        internal readonly List<IntPtr> Windows = new List<IntPtr>();
        internal readonly HashSet<IntPtr> Popups = new HashSet<IntPtr>();
        internal string Exe { get { return System.IO.Path.GetFileName(Path); } }
        internal string DisplayName { get { return displayName ?? (displayName = Catalog.DisplayName(this)); } }
        internal string Key { get { return Pid + "/" + Start; } }
        internal string GrantKey { get { return (Id.Length>0 ? Id : Path).ToLowerInvariant(); } }
        internal bool Owns(IntPtr h) {
            App now=Native.Owner(h);
            return now!=null && now.Key==Key && now.GrantKey==GrantKey;
        }
        internal static App Find(List<App> apps, string query) {
            if (String.IsNullOrWhiteSpace(query)) throw new Refused("An application name, executable, AUMID or process ID is required.");
            query=query.Trim();
            var exact=apps.Where(a=>new[]{a.Pid.ToString(),a.Exe,a.Path,a.Id,System.IO.Path.GetFileNameWithoutExtension(a.Path)}
                .Contains(query,StringComparer.OrdinalIgnoreCase)).ToList();
            if(exact.Count==0 && query.All(Char.IsDigit))return null;
            if(exact.Count==0)exact=apps.Where(a=>String.Equals(a.DisplayName,query,StringComparison.OrdinalIgnoreCase)).ToList();
            var matches=exact.Count>0 ? exact : apps.Where(a=>Tools.Has(a.Exe,query)||Tools.Has(a.Id,query)||Tools.Has(a.DisplayName,query)).ToList();
            if (matches.Count>1) throw new Refused("Several applications match. Use the process ID from list_apps.");
            return matches.FirstOrDefault();
        }
    }

    internal static class Tools {
        internal static bool Has(string haystack,string needle) { return haystack.IndexOf(needle,StringComparison.OrdinalIgnoreCase)>=0; }
        internal static string Clip(string s,int max) { return s==null ? "" : s.Length<=max ? s : s.Substring(0,max)+"…"; }
        internal static string OneLine(string s) { return s.Replace("\r","\\r").Replace("\n","\\n").Replace("\t","\\t"); }
    }
}
