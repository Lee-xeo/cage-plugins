using System;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

namespace ComputerUse {
    internal static partial class Board {
        internal const uint UnicodeText=13;
        internal static readonly object Gate=new object();
        [DllImport("user32",CharSet=CharSet.Unicode)] static extern IntPtr CreateWindowEx(int ex,string cls,string name,int style,
            int x,int y,int w,int h,IntPtr parent,IntPtr menu,IntPtr instance,IntPtr param);
        [DllImport("user32")] static extern bool DestroyWindow(IntPtr h);
        [DllImport("user32",SetLastError=true)] static extern bool OpenClipboard(IntPtr owner);
        [DllImport("user32")] static extern IntPtr GetOpenClipboardWindow();
        [DllImport("user32")] static extern bool CloseClipboard();
        [DllImport("user32")] static extern bool EmptyClipboard();
        [DllImport("user32")] static extern bool IsClipboardFormatAvailable(uint fmt);
        [DllImport("user32")] static extern IntPtr GetClipboardData(uint fmt);
        [DllImport("user32")] static extern IntPtr SetClipboardData(uint fmt,IntPtr handle);
        [DllImport("user32")] internal static extern uint GetClipboardSequenceNumber();
        [DllImport("kernel32")] static extern IntPtr GlobalAlloc(uint flags,UIntPtr bytes);
        [DllImport("kernel32")] static extern IntPtr GlobalLock(IntPtr block);
        [DllImport("kernel32")] static extern bool GlobalUnlock(IntPtr block);
        [DllImport("kernel32")] static extern UIntPtr GlobalSize(IntPtr block);
        [DllImport("kernel32")] static extern IntPtr GlobalFree(IntPtr block);
        static string ClipboardHolder() {
            IntPtr window = GetOpenClipboardWindow();
            if (window == IntPtr.Zero) return null;
            int pid = Native.Pid(window);
            if (pid == 0) return null;
            try {
                using (var process = Process.GetProcessById(pid))
                    return process.ProcessName + " (PID " + pid + ")";
            } catch (ArgumentException) {
                return "PID " + pid;
            } catch (InvalidOperationException) {
                return "PID " + pid;
            } catch (System.ComponentModel.Win32Exception) {
                return "PID " + pid;
            }
        }

        internal sealed class Open : IDisposable {
            IntPtr owner;
            internal Open() {
                owner=CreateWindowEx(0,"STATIC","",0,0,0,0,0,new IntPtr(-3),IntPtr.Zero,IntPtr.Zero,IntPtr.Zero);
                if(owner==IntPtr.Zero) throw new Refused("Cannot create a clipboard owner.");
                int error = 0, delay = 10;
                string holder = null;
                bool opened = false;
                try {
                    for (int i = 0; i < 10; i++) {
                        if (OpenClipboard(owner)) { opened = true; return; }
                        error = Marshal.GetLastWin32Error();
                        holder = ClipboardHolder() ?? holder;
                        if (i == 9 || (error != 5 && error != 170)) break;
                        Thread.Sleep(delay);
                        delay = Math.Min(200, delay * 2);
                    }
                } finally {
                    if (!opened) DestroyWindow(owner);
                }
                throw new Refused("Windows could not open the clipboard (error " + error + "). " +
                    (holder == null ? "Windows did not report a window holding it. Try again when the desktop clipboard is available." :
                     "Observed it held by " + holder + ". Try again after that process releases it."));
            }
            public void Dispose(){ CloseClipboard();DestroyWindow(owner); }
        }
        internal static void Clear() {
            if(!EmptyClipboard()) throw new Refused("Could not replace the clipboard.");
        }
        internal static void Put(uint format,byte[] bytes) {
            IntPtr block=GlobalAlloc(2,new UIntPtr((uint)Math.Max(1,bytes.Length)));
            if(block==IntPtr.Zero) throw new Refused("Could not allocate clipboard data.");
            try {
                IntPtr p=GlobalLock(block);
                if(p==IntPtr.Zero) throw new Refused("Could not lock clipboard data.");
                try {Marshal.Copy(bytes,0,p,bytes.Length);} finally {GlobalUnlock(block);}
                if(SetClipboardData(format,block)==IntPtr.Zero) throw new Refused("Could not publish clipboard data.");
                block=IntPtr.Zero;
            } finally {if(block!=IntPtr.Zero) GlobalFree(block);}
        }
        internal static string Read() {
            lock(Gate) using(new Open()) {
                if(!IsClipboardFormatAvailable(UnicodeText)) return "(no text on the clipboard)";
                IntPtr block=GetClipboardData(UnicodeText), p=GlobalLock(block);
                if(p==IntPtr.Zero) throw new Refused("Could not read clipboard text.");
                try {
                    int size=(int)Math.Min(2001UL,GlobalSize(block).ToUInt64()/2);
                    string s=Marshal.PtrToStringUni(p,size);
                    int zero=s.IndexOf('\0');
                    return zero>=0 ? s.Substring(0,zero) : Tools.Clip(s,2000);
                } finally {GlobalUnlock(block);}
            }
        }
        internal static string Write(string s) {
            lock(Gate) using(new Open()) { StopControl.Check();Clear(); Put(UnicodeText,Encoding.Unicode.GetBytes(s+"\0")); }
            return "Wrote "+s.Length+" characters to the clipboard.";
        }
    }
}
