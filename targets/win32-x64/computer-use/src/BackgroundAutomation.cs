using System;
using System.Linq;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Automation;
using System.Windows.Automation.Text;

namespace ComputerUse {
    // UIAutomationClient.idl. Gaps preserve the slots of unused SDK methods.
    [ComImport, Guid("34723aff-0c9d-49d0-9896-7ab52df8cd8a"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IAutomation2 {
        void _VtblGap1_3();
        INativeElement ElementFromHandle(IntPtr hwnd);
        void _VtblGap2_16();
        ICondition CreatePropertyCondition(int property, [MarshalAs(UnmanagedType.Struct)] object value);
        void _VtblGap3_34();
        int GetAutoSetFocus();
        void SetAutoSetFocus(int enabled);
        uint GetConnectionTimeout();
        void SetConnectionTimeout(uint milliseconds);
        uint GetTransactionTimeout();
        void SetTransactionTimeout(uint milliseconds);
    }

    [ComImport, Guid("d22108aa-8ac5-49a5-837b-37bbb3d7591e"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface INativeElement {
        void _VtblGap1_1();
        [return: MarshalAs(UnmanagedType.SafeArray, SafeArraySubType=VarEnum.VT_I4)]
        int[] GetRuntimeId();
        INativeElement FindFirst(TreeScope scope, [MarshalAs(UnmanagedType.Interface)] ICondition condition);
        void _VtblGap2_10();
        [return: MarshalAs(UnmanagedType.IUnknown)]
        object GetCurrentPattern(int pattern);
    }

    [ComImport, Guid("352ffba8-0973-437c-a61f-f64cafd81df9"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface ICondition { }
    [ComImport, Guid("fb377fbe-8ea6-46d5-9c73-6499642d3059"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IInvoke { void Invoke(); }

    [ComImport, Guid("94cf8058-9b8d-4ab9-8bfd-4cd0a33c8c70"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IToggle { void Toggle(); }
    [ComImport, Guid("a94cd8b1-0844-4cd6-9d2d-640537ab39e9"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IValue { void SetValue([MarshalAs(UnmanagedType.BStr)] string value); }
    [ComImport, Guid("59213f4f-7346-49e5-b120-80555987a148"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IRangeValue { void SetValue(double value); }
    [ComImport, Guid("a8efa66a-0fda-421a-9194-38021f3578ea"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface ISelectionItem { void Select(); void AddToSelection(); void RemoveFromSelection(); }
    [ComImport, Guid("619be086-1f4e-4ee4-bafa-210128738730"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IExpandCollapse { void Expand(); void Collapse(); }
    [ComImport, Guid("88f4d42a-e881-459d-a77c-73bbbb7e02dc"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IScroll { void _VtblGap1_1(); void SetScrollPercent(double horizontal,double vertical); }
    [ComImport, Guid("b488300f-d015-4f19-9c29-bb595e3645ef"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IScrollItem { void ScrollIntoView(); }

    [ComImport, Guid("32eba289-3583-42c9-9c59-3b6d9a1e9b6a"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IText {
        void _VtblGap1_4();
        INativeTextRange GetDocumentRange();
    }
    [ComImport, Guid("a543cc6a-f4ae-494b-8239-c814481187a8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface INativeTextRange {
        void _VtblGap1_5();
        INativeTextRange FindText([MarshalAs(UnmanagedType.BStr)] string text,int backward,int ignoreCase);
        void _VtblGap2_4();
        int Move(TextUnit unit,int count);
        void _VtblGap3_1();
        void MoveEndpointByRange(TextPatternRangeEndpoint endpoint,INativeTextRange target,TextPatternRangeEndpoint targetEndpoint);
        void Select();
    }

    internal static class BackgroundAutomation {
        [ThreadStatic] static IAutomation2 client;
        static readonly ConditionalWeakTable<AutomationElement,UiNode> snapshotNodes=new ConditionalWeakTable<AutomationElement,UiNode>();
        internal static void Remember(UiNode node) {snapshotNodes.GetValue(node.Element,element=>node);}
        static IAutomation2 Client {
            get {
                if(client==null) {
                    var type=Type.GetTypeFromCLSID(new Guid("e22ad333-b25f-460c-83d0-0581107395c9"), true);
                    var instance=(IAutomation2)Activator.CreateInstance(type);
                    instance.SetAutoSetFocus(0);
                    instance.SetConnectionTimeout(5000);
                    instance.SetTransactionTimeout(12000);
                    if(instance.GetAutoSetFocus()!=0) throw new Refused("Automatic focus could not be disabled.");
                    client=instance;
                }
                return client;
            }
        }
        static IntPtr NearestWindow(AutomationElement element) {
            for(var ancestor=element;ancestor!=null;ancestor=TreeWalker.RawViewWalker.GetParent(ancestor)) {
                int handle=ancestor.Current.NativeWindowHandle;
                if(handle!=0)return new IntPtr(handle);
            }
            throw new Refused("The control has no native window.");
        }
        static IntPtr Scope(AutomationElement element,UiNode node) {
            if(node!=null && node.ScopeWindow!=IntPtr.Zero && Native.IsWindow(node.ScopeWindow))return node.ScopeWindow;
            return NearestWindow(element);
        }
        static INativeElement Resolve(AutomationElement element,UiNode node) {
            // A virtual item may only have an HWND on one of its ancestors. The runtime ID
            // must still match inside that native subtree, including for overlapping windows.
            int[] id=node==null || node.RuntimeId==null ? element.GetRuntimeId() : node.RuntimeId;
            var automation=Client;
            var root=automation.ElementFromHandle(Scope(element,node));
            var current=root;
            if(!root.GetRuntimeId().SequenceEqual(id)) {
                var condition=automation.CreatePropertyCondition(AutomationElement.RuntimeIdProperty.Id,id);
                current=root.FindFirst(TreeScope.Subtree,condition);
            }
            if(current==null || !current.GetRuntimeId().SequenceEqual(id))
                throw new Refused("The control no longer matches its window. Read the window again.");
            return current;
        }
        internal static T Pattern<T>(AutomationElement element, AutomationPattern pattern) where T:class {
            UiNode node;
            snapshotNodes.TryGetValue(element,out node);
            if((pattern==InvokePattern.Pattern || pattern==ExpandCollapsePattern.Pattern) && element.Current.ControlType==ControlType.MenuItem) {
                var h=Scope(element,node);
                if(Native.Class(h).StartsWith("WindowsForms10.",StringComparison.OrdinalIgnoreCase) &&
                   Native.GetAncestor(h,3)!=Native.GetForegroundWindow())
                    throw new Refused("Use app_menu with the menu path for this background menu.");
            }
            T action=null;
            if(node!=null && node.NativeElement!=null) {
                try {action=node.NativeElement.GetCurrentPattern(pattern.Id) as T;}
                catch(COMException error) {
                    const int unavailable=unchecked((int)0x80040201), disconnected=unchecked((int)0x80010108);
                    if(error.ErrorCode!=unavailable && error.ErrorCode!=disconnected)throw;
                }
                if(action==null)node.NativeElement=null;
            }
            if(action==null) {
                var native=Resolve(element,node);
                action=native.GetCurrentPattern(pattern.Id) as T;
                if(node!=null && action!=null)node.NativeElement=native;
            }
            StopControl.Check();
            if(action==null) throw new Refused("The native control does not offer the requested pattern.");
            return action;
        }
        // Classic Edit's TextPattern provider explicitly focuses the control inside
        // Select, Move and MoveEndpointByRange. EM_GETSEL / EM_SETSEL use UTF-16 offsets.
        internal static IntPtr BackgroundEdit(AutomationElement e) {
            IntPtr h=new IntPtr(e.Current.NativeWindowHandle);
            if(h==IntPtr.Zero || Native.Pid(h)!=e.Current.ProcessId)
                return IntPtr.Zero;
            string cls=Native.Class(h);
            return cls.Equals("Edit",StringComparison.OrdinalIgnoreCase) ||
                   cls.StartsWith("WindowsForms10.EDIT.",StringComparison.OrdinalIgnoreCase) ? h : IntPtr.Zero;
        }
        internal static IntPtr RichEdit(AutomationElement e) {
            var h = new IntPtr(e.Current.NativeWindowHandle);
            return h != IntPtr.Zero && Native.Pid(h) == e.Current.ProcessId &&
                Native.Class(h).Equals("RichEditD2DPT", StringComparison.OrdinalIgnoreCase) ? h : IntPtr.Zero;
        }
        [DllImport("user32",EntryPoint="SendMessageTimeoutW",SetLastError=true)]
        static extern IntPtr GetEditSelection(IntPtr h,uint message,out int start,out int end,uint flags,uint timeout,out UIntPtr result);
        [DllImport("user32",EntryPoint="SendMessageTimeoutW",SetLastError=true)]
        static extern IntPtr SetEditSelection(IntPtr h,uint message,IntPtr start,IntPtr end,uint flags,uint timeout,out UIntPtr result);
        [DllImport("user32",EntryPoint="SendMessageTimeoutW",CharSet=CharSet.Unicode)]
        static extern IntPtr ReplaceEditSelection(IntPtr h,uint message,IntPtr undo,string text,uint flags,uint timeout,out UIntPtr result);
        [DllImport("user32",EntryPoint="SendMessageTimeoutW",CharSet=CharSet.Unicode)]
        static extern IntPtr ReadEditText(IntPtr h,uint message,IntPtr capacity,StringBuilder text,uint flags,uint timeout,out UIntPtr result);
        [DllImport("user32",EntryPoint="GetWindowLongW")]
        static extern int EditStyle(IntPtr hwnd,int index);
        internal static bool EditReadOnly(IntPtr h) { return (EditStyle(h,-16)&0x0800)!=0; }
        internal static string EditText(IntPtr h) {
            UIntPtr length, read;
            if(ReadEditText(h,0x000e,IntPtr.Zero,null,2,1000,out length)==IntPtr.Zero)
                throw new Refused("The editor did not return the text length.");
            int capacity=checked((int)length.ToUInt64()+1);
            var contents=new StringBuilder(capacity);
            if(ReadEditText(h,0x000d,new IntPtr(capacity),contents,2,1000,out read)==IntPtr.Zero ||
                read.ToUInt64()!=length.ToUInt64())
                throw new Refused("The editor text could not be read consistently.");
            return contents.ToString();
        }
        internal static void ReplaceSelection(IntPtr h, string text, int start) {
            UIntPtr result;
            // EM_REPLACESEL is a system message. Windows marshals its string across processes.
            if (ReplaceEditSelection(h,0x00c2,new IntPtr(1),text,2,1200,out result) == IntPtr.Zero)
                throw new Refused("Windows did not confirm the edit at character " + start + ". Read the field before retrying.");
        }
        internal static void Selection(IntPtr h,out int start,out int end) {
            UIntPtr result;
            if(GetEditSelection(h,0x00b0,out start,out end,2,750,out result)==IntPtr.Zero)
                throw new Refused("The edit control did not return its selection.");
        }
        internal static void Select(IntPtr h,int start,int end) {
            UIntPtr result;
            if(SetEditSelection(h,0x00b1,new IntPtr(start),new IntPtr(end),2,750,out result)==IntPtr.Zero)
                throw new Refused("The edit control did not respond.");
            int actualStart,actualEnd;
            Selection(h,out actualStart,out actualEnd);
            if(actualStart!=start || actualEnd!=end) throw new Refused("The edit control did not accept the selected range.");
        }
        [DllImport("oleacc")]
        static extern int AccessibleObjectFromWindow(IntPtr window,uint objectId,ref Guid iid,
            [MarshalAs(UnmanagedType.Interface)] out Accessibility.IAccessible result);
        internal static Accessibility.IAccessible AccessibleClient(IntPtr hwnd) {
            Guid iid=typeof(Accessibility.IAccessible).GUID;
            Accessibility.IAccessible control;
            return AccessibleObjectFromWindow(hwnd,0xFFFFFFFC,ref iid,out control)<0 ? null : control;
        }
        static bool ClassicButtonAction(AutomationElement e) {
            IntPtr h=new IntPtr(e.Current.NativeWindowHandle);
            if(h==IntPtr.Zero || Native.Pid(h)!=e.Current.ProcessId || !Native.Class(h).StartsWith("WindowsForms10.BUTTON.",StringComparison.OrdinalIgnoreCase))
                return false;
            if(!e.Current.IsEnabled) throw new Refused("The control is disabled.");
            // The MSAA UIA proxy focuses an HWND before Invoke/Toggle. Call the button's
            // own default action directly to avoid that additional focus request.
            var control=AccessibleClient(h);
            if(control==null)throw new Refused("The button no longer exposes its default action.");
            control.accDoDefaultAction(0);
            return true;
        }
        internal static void Invoke(AutomationElement e) {
            StopControl.Check();
            if(ClassicButtonAction(e))return;
            Pattern<IInvoke>(e,InvokePattern.Pattern).Invoke();
        }
        internal static void Toggle(AutomationElement e) {
            StopControl.Check();
            if(!ClassicButtonAction(e)) Pattern<IToggle>(e,TogglePattern.Pattern).Toggle();
        }
    }
}
