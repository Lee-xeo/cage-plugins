using System;
using System.Collections.Generic;
using System.Drawing;
using System.Linq;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Automation;
using Map = System.Collections.Generic.Dictionary<string,object>;
using A = System.Windows.Automation.AutomationElement;

namespace ComputerUse {
    internal sealed class WindowInput : IDisposable {
        [StructLayout(LayoutKind.Sequential)] struct MouseInput {internal int dx,dy;internal uint data,flags,time;internal UIntPtr extra;}
        [StructLayout(LayoutKind.Sequential)] struct KeyInput {internal ushort key,scan;internal uint flags,time;internal UIntPtr extra;}
        [StructLayout(LayoutKind.Explicit)] struct Payload {[FieldOffset(0)]internal MouseInput mouse;[FieldOffset(0)]internal KeyInput key;}
        [StructLayout(LayoutKind.Sequential)] struct Input {internal uint kind;internal Payload data;}
        [StructLayout(LayoutKind.Sequential)] struct ThreadInfo {internal uint size,flags;internal IntPtr active,focus,capture,menu,move,caret;internal Native.Rect rect;}
        [DllImport("user32",SetLastError=true)] static extern uint SendInput(uint count,Input[] events,int size);
        [DllImport("user32",EntryPoint="PostMessageW",SetLastError=true)] static extern bool Post(IntPtr h,uint msg,IntPtr w,IntPtr l);
        [DllImport("user32",EntryPoint="SendMessageTimeoutW")] static extern IntPtr Send(IntPtr h,uint msg,IntPtr w,IntPtr l,uint flags,uint timeout,out UIntPtr result);
        [DllImport("user32")] static extern IntPtr ChildWindowFromPointEx(IntPtr parent,Point pt,uint flags);
        [DllImport("user32")] static extern bool ScreenToClient(IntPtr h,ref Point pt);
        [DllImport("user32")] static extern bool GetGUIThreadInfo(uint thread,ref ThreadInfo info);
        [DllImport("user32")] static extern IntPtr WindowFromPoint(Point pt);
        [DllImport("user32")] static extern bool GetCursorPos(out Point pt);
        [DllImport("user32")] static extern int GetSystemMetrics(int index);
        [DllImport("user32")] static extern short GetAsyncKeyState(int key);
        [DllImport("user32")] static extern uint MapVirtualKey(uint code,uint type);
        internal static readonly UIntPtr OwnInput=new UIntPtr(0x43555345u);
        static readonly object physical=new object();
        readonly App app;
        readonly View view;
        readonly bool front;
        readonly List<Action> releases=new List<Action>();
        IntPtr child;
        Point last,originalPointer;
        bool moved,locked;
        internal WindowInput(App target,View window,bool foreground) {
            app=target;view=window;front=foreground;
            if(front) {Monitor.Enter(physical);locked=true;GetCursorPos(out originalPointer);}
        }
        internal void Check() {
            StopControl.Check();
            if(!app.Owns(view.Window) || (child!=IntPtr.Zero && !Belongs(child)))throw new Refused("The input target has closed or changed.");
            if(front && Native.GetForegroundWindow()!=view.Window)throw new Refused("Place the target window in front first.");
        }
        bool Belongs(IntPtr h) {
            return h!=IntPtr.Zero && Native.GetAncestor(h,2)==view.Window &&
                (Native.Pid(h)==app.Pid || Native.Pid(h)==Native.Pid(view.Window));
        }
        internal void Pause(int milliseconds) {
            int left=milliseconds;
            for(;;) {Check();if(left<=0)return;int step=Math.Min(left,20);StopControl.Wait(step);left-=step;}
        }
        internal static Point Location(View v,Map args,string prefix) {
            string id=prefix+"element";
            if(args.ContainsKey(id)) {
                var n=v.Node(args.Int(id,0,1,Int32.MaxValue));
                var owner=Native.Owner(v.Window);
                if(owner==null)throw new Refused("The target window is no longer available.");
                Actions.InWindow(owner,v,n.Element);
                var r=n.Element.Current.BoundingRectangle;
                if(r.IsEmpty || n.Element.Current.IsOffscreen)throw new Refused("The control has no visible position.");
                var pt=new Point((int)Math.Floor(r.X+r.Width/2),(int)Math.Floor(r.Y+r.Height/2));
                if(!Native.Frame(v.Window).Contains(pt))throw new Refused("The control is outside the target window.");
                return pt;
            }
            var p=Actions.ScreenPoint(v,args,prefix);
            return new Point((int)Math.Floor(p.X),(int)Math.Floor(p.Y));
        }
        static IntPtr Packed(Point p) {return new IntPtr(unchecked((p.Y<<16)|(p.X&65535)));}
        IntPtr At(Point screen) {
            IntPtr h=view.Window;
            for(int i=0;i<32;i++) {
                Point p=screen;if(!ScreenToClient(h,ref p))break;
                IntPtr next=ChildWindowFromPointEx(h,p,7);
                if(next==IntPtr.Zero || next==h || !Belongs(next))break;
                h=next;
            }
            return h;
        }
        internal void Target(UiNode n) {
            Check();
            IntPtr h=IntPtr.Zero;
            int pid;
            var info=new ThreadInfo {size=(uint)Marshal.SizeOf(typeof(ThreadInfo))};
            uint tid=Native.GetWindowThreadProcessId(view.Window,out pid);
            if(n!=null && front && !n.Element.Current.HasKeyboardFocus) {
                n.Element.SetFocus();Check();
                if(!n.Element.Current.HasKeyboardFocus)throw new Refused("The requested field did not take keyboard focus.");
            }
            if(n!=null && !front) {
                int handle=n.Element.Current.NativeWindowHandle;
                if(handle!=0)h=new IntPtr(handle);
                else if(!n.Element.Current.HasKeyboardFocus)throw new Refused("This field has no background input handle. Place the window in front.");
            }
            if(h==IntPtr.Zero && GetGUIThreadInfo(tid,ref info) && Belongs(info.focus))h=info.focus;
            if(h==IntPtr.Zero && n!=null && !front)throw new Refused("The field is not ready for background input.");
            child=h==IntPtr.Zero ? view.Window : h;Check();
        }
        void Message(uint msg,IntPtr w,IntPtr l) {
            if(!Post(child,msg,w,l))throw new Refused("Windows rejected the window message. Check the application's permission level.");
        }
        static void Inject(Input input) {
            if(SendInput(1,new[]{input},Marshal.SizeOf(typeof(Input)))!=1)
                throw new Refused("Windows rejected foreground input. Check the application's permission level.");
        }
        static void Mouse(uint flags,uint data=0,int x=0,int y=0) {
            Inject(new Input {data=new Payload {mouse=new MouseInput{dx=x,dy=y,data=data,flags=flags,extra=OwnInput}}});
        }
        static void MoveReal(Point pt) {
            int w=Math.Max(1,GetSystemMetrics(78)-1),h=Math.Max(1,GetSystemMetrics(79)-1);
            Mouse(0xC001,0,(int)Math.Round((pt.X-GetSystemMetrics(76))*65535.0/w),(int)Math.Round((pt.Y-GetSystemMetrics(77))*65535.0/h));
        }
        void Move(Point pt,int bits) {
            Check();
            if(front) {
                if(!Belongs(WindowFromPoint(pt)))throw new Refused("Another window covers part of the input path.");
                MoveReal(pt);moved=true;
            } else {
                Point local=pt;if(!ScreenToClient(child,ref local))throw new Refused("The control has closed.");
                Message(0x200,new IntPtr(bits),Packed(local));
            }
            last=pt;Activity.Move(pt);
        }
        void Button(int index,bool down,int bits,Point pt,bool twice) {
            if(front) {Mouse((uint)((down?2:4)<<(index*2)));return;}
            Point local=pt;ScreenToClient(child,ref local);
            Message((uint)(0x201+3*index+(down?(twice?2:0):1)),new IntPtr(bits),Packed(local));
        }
        static int ButtonBit(int i) {return i==0?1:i==1?2:16;}
        void Release(Action action) {action();releases.Remove(action);}
        static int Modifier(string name) {
            switch(name.ToLowerInvariant().Trim()){
                case "ctrl":case "control":case "mod":case "cmd":case "command":return 17;
                case "shift":return 16;case "alt":case "option":return 18;
                case "win":case "windows":case "meta":case "super":return 91;
                default:throw new Refused("Unknown modifier key.");
            }
        }
        List<int> Modifiers(object[] input) {
            if(input.Any(o=>!(o is string)))throw new Refused("Modifiers must be key names.");
            return input.Cast<string>().Select(Modifier).Distinct().ToList();
        }
        static bool Extended(int vk){return (vk>=33 && vk<=46)||vk==91||vk==92||vk==111;}
        void Key(int code,bool down,bool alt) {
            uint scan=MapVirtualKey((uint)code,0);
            if(front)Inject(new Input{kind=1,data=new Payload{key=new KeyInput{key=(ushort)code,extra=OwnInput,scan=(ushort)scan,flags=(Extended(code)?1u:0u)|(down?0u:2u)}}});
            else {
                uint value=1|(scan<<16)|(Extended(code)?1u<<24:0)|(alt?1u<<29:0)|(down?0:0xC0000000);
                Message((uint)((alt?0x104:0x100)+(down?0:1)),new IntPtr(code),new IntPtr(unchecked((int)value)));
            }
        }
        void HoldModifiers(List<int> mods) {
            foreach(int k in mods) {
                Check();if(front && (GetAsyncKeyState(k)&0x8000)!=0)continue;
                bool alt=k==18;Key(k,true,alt);int owned=k;releases.Add(delegate{Key(owned,false,alt);});
            }
        }
        internal string Pointer(Map a,bool drag) {
            Point start=Location(view,a,drag?"from_":""),end=drag?Location(view,a,"to_"):start;
            string button=a.Str("button","left");
            int index=Array.IndexOf(new[]{"left","right","middle"},button);
            if(index<0)throw new Refused("Unknown mouse button.");
            int count=drag?1:a.Int("count",1,1,3);
            int hold=(int)(1000*a.Number("duration",drag?.12:0,0,drag?5:10));
            child=At(start);Check();
            var modifiers=Modifiers(a.Items("modifiers"));HoldModifiers(modifiers);
            int bits=(modifiers.Contains(16)?4:0)|(modifiers.Contains(17)?8:0),pressed=bits|ButtonBit(index);
            for(int i=0;i<count;i++) {
                Move(start,bits);Check();Button(index,true,pressed,start,i==1);
                Action up=delegate{Button(index,false,bits,last,false);};releases.Add(up);
                if(drag || hold>=120)Activity.Hold(true);
                Pause(hold);
                if(drag)for(int step=1;step<=12;step++) {
                    Point p=new Point(start.X+(end.X-start.X)*step/12,start.Y+(end.Y-start.Y)*step/12);
                    Move(p,pressed);Pause(12);
                }
                Release(up);
                if(drag || hold>=120)Activity.Hold(false);
                if(i+1<count)Pause(45);
            }
            return front?"Sent pointer input to the foreground window.":"Sent mouse messages to the target control. Check app_state. If unchanged, place the window in front and use foreground input.";
        }
        static int KeyCode(string key) {
            if(key.Length==1 && ((key[0]>='A'&&key[0]<='Z') || (key[0]>='0' && key[0]<='9')))return key[0];
            int n;if(key.StartsWith("F") && Int32.TryParse(key.Substring(1),out n) && n>=1 && n<=24)return 111+n;
            switch(key) {
                case "RETURN":case "ENTER":return 13;case "ESC":case "ESCAPE":return 27;case "TAB":return 9;
                case "BACKSPACE":return 8;case "DELETE":case "DEL":return 46;case "SPACE":return 32;case "INSERT":return 45;
                case "LEFT":return 37;case "UP":return 38;case "RIGHT":return 39;case "DOWN":return 40;
                case "HOME":return 36;case "END":return 35;case "PAGEUP":case "PGUP":return 33;case "PAGEDOWN":case "PGDN":return 34;
                case "PLUS":case "=":return 187;case "-":case "MINUS":return 189;case ",":return 188;case ".":return 190;
                case "/":return 191;case "[":return 219;case "]":return 221;case "\\":return 220;case ";":return 186;case "'":return 222;
                default:throw new Refused("Unknown Windows key name.");
            }
        }
        internal string Keys(Map a) {
            Target(null);
            var parts=(a.Str("keys")??"").ToUpperInvariant().Split('+');
            var mods=Modifiers(parts.Take(parts.Length-1).Cast<object>().ToArray());
            int vk=KeyCode(parts.Last().Trim()),count=a.Int("count",1,1,20);
            int hold=(int)(a.Number("duration",0,0,10)*1000);
            string cls=Native.Class(child);
            if(!front && hold==0 && mods.SequenceEqual(new[]{17}) &&
               (cls.Equals("Edit",StringComparison.OrdinalIgnoreCase)||cls.StartsWith("WindowsForms10.EDIT.",StringComparison.OrdinalIgnoreCase))) {
                var edits=new Dictionary<int,uint>{{65,0x00b1},{67,0x301},{88,0x300},{86,0x302},{90,0x304}};
                uint message;
                if(edits.TryGetValue(vk,out message)) {
                    for(int i=0;i<count;i++){Check();Message(message,IntPtr.Zero,vk==65?new IntPtr(-1):IntPtr.Zero);}
                    return "Sent the editing command to the target field.";
                }
            }
            HoldModifiers(mods);bool alt=mods.Contains(18);
            for(int i=0;i<count;i++) {
                Check();if(front && (GetAsyncKeyState(vk)&0x8000)!=0)throw new Refused("The user is already holding this key.");
                Key(vk,true,alt);Action up=delegate{Key(vk,false,alt);};releases.Add(up);
                Pause(hold);Release(up);if(i+1<count)Pause(25);
            }
            return front?"Sent the key to the foreground window.":"Sent key messages to the target control. Check app_state. If unchanged, place the window in front and use foreground input.";
        }
        internal string Type(UiNode n,string text) {
            if(n!=null && n.Element.Current.IsPassword)throw new Refused("Typing into password fields is unavailable.");
            Target(n);
            foreach(char ch in text) {
                Check();
                if(front) {
                    var input=new Input {kind=1,data=new Payload{key=new KeyInput{scan=ch,flags=4,extra=OwnInput}}};
                    Inject(input);
                    input.data.key.flags=6;Inject(input);
                } else Message(0x102,new IntPtr(ch),new IntPtr(1));
            }
            return front?"Sent Unicode keyboard input to the foreground field.":"Sent Unicode characters to the selected control. Check the result with app_state.";
        }
        internal bool Paste(UiNode n) {
            var windowClass=Native.Class(view.Window);
            bool virtualField=n!=null && n.Element.Current.NativeWindowHandle==0;
            bool customWindow=windowClass.StartsWith("Chrome_WidgetWin_",StringComparison.OrdinalIgnoreCase) ||
                windowClass.StartsWith("HwndWrapper",StringComparison.OrdinalIgnoreCase) ||
                windowClass=="ApplicationFrameWindow" || windowClass=="WinUIDesktopWin32WindowClass";
            // A focused custom renderer typically implements the keyboard paste command itself.
            // Choose one route before delivery to avoid a double paste when text looks unchanged.
            if((customWindow || virtualField) && Native.GetForegroundWindow()==view.Window) {
                using(var keyboard=new WindowInput(app,view,true)) {
                    keyboard.Target(n);
                    keyboard.Keys(new Map{{"keys","Ctrl+V"}});
                }
                return true;
            }
            Target(n);
            UIntPtr result;
            if(Send(child,0x302,IntPtr.Zero,IntPtr.Zero,2,1200,out result)==IntPtr.Zero)
                throw new Refused("The target did not acknowledge the paste request. Place the window in front to use its keyboard paste command.");
            return false;
        }
        internal string Scroll(Map a,UiNode n) {
            int delta=(int)Math.Round(360*a.Number("pages",1,0.1,20));
            string direction=a.Str("direction","down");
            if(!new[]{"up","down","left","right"}.Contains(direction))throw new Refused("Unknown scroll direction.");
            bool horizontal=direction=="left"||direction=="right";
            if(direction=="down"||direction=="left")delta=-delta;
            var frame=Native.Frame(view.Window);
            var pt=n==null?new Point(frame.Left+frame.Width/2,frame.Top+frame.Height/2):Location(view,a,"");
            child=At(pt);Check();
            if(front){Move(pt,0);Mouse(horizontal?0x1000u:0x800u,unchecked((uint)delta));}
            else Message(horizontal?0x20Eu:0x20Au,new IntPtr(delta<<16),Packed(pt));
            return "Sent wheel input to the target window.";
        }
        public void Dispose() {
            for(int i=releases.Count-1;i>=0;i--)try{releases[i]();}catch(Exception){}
            try {Point p;if(moved && GetCursorPos(out p) && Math.Abs(p.X-last.X)<=1 && Math.Abs(p.Y-last.Y)<=1)MoveReal(originalPointer);}
            finally {if(locked)Monitor.Exit(physical);}
        }
    }
}
