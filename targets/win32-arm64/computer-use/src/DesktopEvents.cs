using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;

namespace ComputerUse {
    internal static partial class DesktopEvents {
        delegate void EventProc(IntPtr hook,uint kind,IntPtr hwnd,int obj,int child,uint thread,uint time);
        [DllImport("user32")] static extern IntPtr SetWinEventHook(uint first,uint last,IntPtr module,EventProc callback,uint pid,uint thread,uint flags);
        [DllImport("user32")] static extern bool UnhookWinEvent(IntPtr hook);
        static readonly object gate=new object();
        static readonly Queue<KeyValuePair<long,IntPtr>> changes=new Queue<KeyValuePair<long,IntPtr>>();
        static readonly EventProc notification=OnForeground;
        static readonly EventProc indicatorNotification=OnIndicatorWindowEvent;
        static IntPtr[] positionHooks;
        static readonly ManualResetEvent ready=new ManualResetEvent(false),closed=new ManualResetEvent(false);
        static long serial;
        static Control dispatcher;
        static ApplicationContext context;
        internal static void Start() {
            var thread=new Thread(delegate() {
                try {
                    Native.Dpi();
                    using(var window=new Control()) using(var loop=new ApplicationContext()) {
                        var handle=window.Handle;
                        dispatcher=window;context=loop;
                        IntPtr hook=SetWinEventHook(3,3,IntPtr.Zero,notification,0,0,0);
                        try { StartIndicators();ready.Set();Application.Run(loop); }
                        finally {
                            StopIndicators();
                            if(hook!=IntPtr.Zero)UnhookWinEvent(hook);
                            TrackIndicatorWindows(false);
                        }
                    }
                } catch(Exception ex) {Console.Error.WriteLine(ex.Message);}
                finally {dispatcher=null;ready.Set();closed.Set();}
            });
            thread.IsBackground=true;thread.SetApartmentState(ApartmentState.STA);thread.Start();
            ready.WaitOne(2500);
        }
        static partial void StartIndicators();
        static partial void StopIndicators();
        static void TrackIndicatorWindows(bool visible) {
            if(visible && positionHooks==null) {
                positionHooks=new[] {
                    SetWinEventHook(0x8001,0x8004,IntPtr.Zero,indicatorNotification,0,0,2),
                    SetWinEventHook(0x800B,0x800B,IntPtr.Zero,indicatorNotification,0,0,2),
                    SetWinEventHook(0x8017,0x8018,IntPtr.Zero,indicatorNotification,0,0,2)
                };
            } else if(!visible && positionHooks!=null) {
                foreach(var hook in positionHooks)if(hook!=IntPtr.Zero)UnhookWinEvent(hook);
                positionHooks=null;
            }
        }
        internal static void Post(Action work) {
            try {var d=dispatcher;if(d!=null && d.IsHandleCreated)d.BeginInvoke(work);}
            catch(InvalidOperationException) { }
        }
        internal static void Stop(int milliseconds = 2000) {Post(delegate {if(context!=null)context.ExitThread();});closed.WaitOne(milliseconds);}
        static void OnForeground(IntPtr hook,uint kind,IntPtr hwnd,int obj,int child,uint thread,uint time) {
            if(hwnd==IntPtr.Zero)return;
            lock(gate) {
                changes.Enqueue(new KeyValuePair<long,IntPtr>(++serial,hwnd));
                if(changes.Count>128)changes.Dequeue();
            }
            RequestIndicatorRefresh();
        }
        internal static long Sequence {get{lock(gate)return serial;}}
        internal static bool OtherForeground(long since,IntPtr original,Func<IntPtr,bool> target) {
            KeyValuePair<long,IntPtr>[] log;
            lock(gate){if(serial-since>128)return true;log=changes.ToArray();}
            foreach(var e in log)if(e.Key>since && e.Value!=original && !target(e.Value))return true;
            return false;
        }
    }
}
