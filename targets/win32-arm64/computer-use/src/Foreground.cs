using System;
using System.Threading;
using System.Runtime.InteropServices;

namespace ComputerUse {
    // Some UIA providers activate their own window even when invoking a background control.
    internal sealed class ForegroundGuard {
        [StructLayout(LayoutKind.Sequential)] struct LastInput {internal uint size,tick;}
        [DllImport("user32")] static extern bool GetLastInputInfo(ref LastInput info);
        [DllImport("user32")] static extern bool SetForegroundWindow(IntPtr h);
        readonly IntPtr original, target;
        readonly int originalPid, appPid;
        readonly uint input;
        readonly long sequence;
        readonly App chosen;
        internal string Note="";
        static uint Input() {var info=new LastInput {size=8};return GetLastInputInfo(ref info) ? info.tick : 0;}
        internal ForegroundGuard(App app,IntPtr window,bool background) {
            target=window;appPid=app.Pid;chosen=app;sequence=DesktopEvents.Sequence;
            if(background) {original=Native.GetForegroundWindow();originalPid=Native.Pid(original);input=Input();}
        }
        bool Jumped(IntPtr front) {
            if(front==IntPtr.Zero || front==original)return false;
            if(target!=IntPtr.Zero && (front==target || Native.GetAncestor(front,3)==target))return true;
            if(appPid!=0)return Native.Pid(front)==appPid;
            var owner=Native.Owner(front);return owner!=null && owner.GrantKey==chosen.GrantKey;
        }
        internal void Restore() {
            if(original==IntPtr.Zero || original==target || input==0)return;
            // Invoke may return before the provider processes its queued operation.
            bool attempted=false;
            for(int i=0;i<6;i++) {
                if(Input()!=input || !Native.IsWindow(original) || Native.Pid(original)!=originalPid)return;
                IntPtr front=Native.GetForegroundWindow();
                if(Jumped(front)) {
                    if(new Protection().WindowProtected(original))return;
                    if(Input()!=input || Native.GetForegroundWindow()!=front || DesktopEvents.OtherForeground(sequence,original,Jumped))return;
                    attempted=true;
                    if(!SetForegroundWindow(original)) {
                        Note=" The application activated itself and Windows declined to restore the previous foreground.";
                        return;
                    }
                } else if(front==original && attempted) {
                    Note=" The application activated itself. The previous foreground window was restored.";
                } else if(front!=original && front!=IntPtr.Zero)return;
                if(i<5)Thread.Sleep(30);
            }
            if(attempted && Jumped(Native.GetForegroundWindow())) Note="The application activated itself and the previous foreground could not be restored.";
        }
    }
}
