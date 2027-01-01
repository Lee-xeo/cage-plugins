using System;
using System.Collections.Generic;
using System.Linq;
using System.Runtime.InteropServices;
using System.Windows.Forms;
using Accessibility;

namespace ComputerUse {
    // A WinForms MenuStrip can expose its complete menu via MSAA while the drop-down
    // is closed. Opening and then dismissing the visual popup can activate the form.
    internal static class ClassicMenus {
        [DllImport("oleacc")]
        static extern int AccessibleChildren(IAccessible parent,int start,int count,
            [Out,MarshalAs(UnmanagedType.LPArray,ArraySubType=UnmanagedType.Struct,SizeParamIndex=2)] object[] items,out int fetched);

        sealed class Item {
            internal readonly IAccessible Owner;
            internal readonly int Child;
            internal Item(IAccessible owner,int child) {Owner=owner;Child=child;}
            internal string Name {get{return Owner.get_accName(Child)??"";}}
            internal List<Item> MenuItems() {
                var result=new List<Item>();
                if(Child!=0)return result;
                int count=Owner.accChildCount;
                if(count<=0)return result;
                if(count>4096)throw new Refused("The menu has too many items to read.");
                var items=new object[count];
                int fetched;
                Marshal.ThrowExceptionForHR(AccessibleChildren(Owner,0,count,items,out fetched));
                for(int i=0;i<fetched;i++) {
                    var accessible=items[i] as IAccessible;
                    if(accessible==null && !(items[i] is int))continue;
                    var item=accessible==null ? new Item(Owner,(int)items[i]) : new Item(accessible,0);
                    if(Convert.ToInt32(item.Owner.get_accRole(item.Child))==(int)AccessibleRole.MenuItem)
                        result.Add(item);
                }
                return result;
            }
            internal string Describe() {
                string shortcut=Owner.get_accKeyboardShortcut(Child);
                return String.IsNullOrEmpty(shortcut) ? Name : Name+" ("+shortcut+")";
            }
        }
        internal static string ReadOrChoose(IntPtr window,object[] path) {
            if(!Native.Class(window).StartsWith("WindowsForms10.",StringComparison.OrdinalIgnoreCase))return null;
            int pid=Native.Pid(window);
            var items=new List<Item>();
            foreach(var h in Native.Handles(window)) {
                if(Native.Pid(h)!=pid || !Native.IsWindowVisible(h) ||
                   !Native.Class(h).StartsWith("WindowsForms10.Window.",StringComparison.OrdinalIgnoreCase))continue;
                var root=BackgroundAutomation.AccessibleClient(h);
                if(root!=null && Convert.ToInt32(root.get_accRole(0))==(int)AccessibleRole.MenuBar)
                    items.AddRange(new Item(root,0).MenuItems());
            }
            if(items.Count==0)return null;
            for(int index=0;index<path.Length;index++) {
                var item=Actions.FindMenuItem(items,i=>i.Name,(string)path[index]);
                items=item.MenuItems();
                if(items.Count!=0)continue;
                var state=(AccessibleStates)Convert.ToInt32(item.Owner.get_accState(item.Child));
                if((state&AccessibleStates.Unavailable)!=0)throw new Refused("The menu item is disabled.");
                if((state&AccessibleStates.HasPopup)!=0) {
                    if(Native.GetForegroundWindow()==window)return null;
                    throw new Refused("Place the window in front to open this dynamic menu.");
                }
                if(index+1!=path.Length)throw new Refused("That item has no exposed submenu.");
                string title=item.Name;
                item.Owner.accDoDefaultAction(item.Child);
                return "Chose "+title+".";
            }
            return String.Join("\n",items.Select(i=>i.Describe()));
        }
    }
}
