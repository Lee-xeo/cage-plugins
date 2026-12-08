using System;
using System.Collections.Generic;
using System.Collections.Concurrent;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Threading;
using Map=System.Collections.Generic.Dictionary<string,object>;

namespace ComputerUse {
    internal static class Launch {
        static readonly ConcurrentDictionary<string,object> launchLocks=new ConcurrentDictionary<string,object>(StringComparer.OrdinalIgnoreCase);
        [DllImport("user32")] static extern bool SetForegroundWindow(IntPtr h);
        [ComImport,Guid("43826d1e-e718-42ee-bc55-a1e261c37bfe"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        interface IShellItem {}
        [ComImport,Guid("b63ea76d-1f85-456f-a19c-48159efa858b"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        interface IShellItemArray {}
        [ComImport,Guid("2e941141-7f97-4756-ba1d-9decde894a3d"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        interface IActivationManager {
            void _VtblGap1_2();
            uint ActivateForProtocol([MarshalAs(UnmanagedType.LPWStr)]string id,IShellItemArray items);
        }
        [DllImport("shell32",CharSet=CharSet.Unicode,PreserveSig=false)] static extern void SHCreateItemFromParsingName(string name,IntPtr bind,ref Guid iid,out IShellItem item);
        [DllImport("shell32",PreserveSig=false)] static extern void SHCreateShellItemArrayFromShellItem(IShellItem item,ref Guid iid,out IShellItemArray items);
        static void Protocol(string id,string url) {
            Guid itemId=new Guid("43826d1e-e718-42ee-bc55-a1e261c37bfe"),arrayId=new Guid("b63ea76d-1f85-456f-a19c-48159efa858b");
            IShellItem item=null;IShellItemArray items=null;object manager=null;
            try {
                SHCreateItemFromParsingName(url,IntPtr.Zero,ref itemId,out item);
                SHCreateShellItemArrayFromShellItem(item,ref arrayId,out items);
                manager=Activator.CreateInstance(Type.GetTypeFromCLSID(new Guid("45ba127d-10a8-46ea-8ab7-56ea9078943c")));
                ((IActivationManager)manager).ActivateForProtocol(id,items);
            } finally{foreach(var obj in new object[]{manager,items,item})if(obj!=null && Marshal.IsComObject(obj))Marshal.ReleaseComObject(obj);}
        }
        static Installed Find(string name) {
            var found=Catalog.All().Where(i=>new[]{i.Name,i.Id,i.Exe,Path.GetFileNameWithoutExtension(i.Exe)}.Contains(name,StringComparer.OrdinalIgnoreCase)).ToList();
            if(found.Count==0)found=Catalog.All().Where(i=>String.Equals(i.Identity().DisplayName,name,StringComparison.OrdinalIgnoreCase)).ToList();
            if(found.Count==0)throw new Refused("No installed application matches. Choose a name or AUMID from list_apps.");
            var candidates=found.GroupBy(i=>i.Id!=null && i.Id.Contains("!")?i.Id:(String.IsNullOrEmpty(i.File)?i.Id:i.File),StringComparer.OrdinalIgnoreCase).ToList();
            if(candidates.Count!=1)throw new Refused("More than one installed application matches. Use its exact AUMID or executable name.");
            return candidates[0].OrderByDescending(i=>i.Link!=null).First();
        }
        static bool Packaged(string id){return !String.IsNullOrEmpty(id) && id.Contains("!");}
        internal static Result Open(Map args) {
            string wanted=(args.Str("app")??"").Trim();
            if(wanted.Length==0 || wanted.Length>200 || wanted.IndexOfAny(new[]{'/','\\','"','*',':'})>=0 || wanted.Any(Char.IsControl))throw new Refused("Specify an installed application name or AUMID.");
            if(Protection.Named(wanted,wanted))throw new Refused("This application is protected.");
            string url=args.Str("url");Uri uri;
            if(url!=null && (url.Length>4000 || url.Any(c=>Char.IsWhiteSpace(c) || c=='"' || c=='\\') || !Uri.TryCreate(url,UriKind.Absolute,out uri) ||
                (uri.Scheme!="http" && uri.Scheme!="https") || String.IsNullOrEmpty(uri.Host)))throw new Refused("Supply an absolute HTTP or HTTPS address.");
            bool front=args.Flag("foreground");
            var protection=new Protection();
            var running=App.Find(Native.Running(false).Where(a=>!protection.AppProtected(a)).ToList(),wanted);
            Installed item=null;App app=running;
            if(app==null) {
                item=Find(wanted);
                if(Protection.InstalledProtected(item))throw new Refused("This application is protected.");
                app=item.Identity();
            }
            object gate=running==null?launchLocks.GetOrAdd(app.GrantKey,k=>new object()):Controller.SessionFor(app);
            lock(gate) {
                StopControl.Check();
                Access.Admit(app);StopControl.Check();
                using(new Activity(Activity.CursorName(args,null),app.DisplayName,"open_app",System.Windows.Forms.Cursor.Position)) {
                if(running!=null && url==null) {
                    if(front && Native.GetForegroundWindow()!=app.Windows[0] && !SetForegroundWindow(app.Windows[0]))
                        throw new Refused("Windows did not permit foreground activation. Select the window on the desktop.");
                    return new Result().Say("The application is already running.");
                }
                if(url!=null && Rules.Read().Access(app)!="full")throw new Refused("This application is not permitted to open addresses.");
                var guard=new ForegroundGuard(app,IntPtr.Zero,!front);
                if(url!=null && Packaged(app.Id)) Protocol(app.Id,url);
                else {
                    bool shellId=Packaged(app.Id) || (url==null && item!=null && String.IsNullOrEmpty(item.File) && !String.IsNullOrEmpty(item.Id));
                    string target=shellId?"shell:AppsFolder\\"+app.Id:
                        (url==null && item!=null && !String.IsNullOrEmpty(item.Link)?item.Link:app.Path);
                    if(!shellId && (!Path.IsPathRooted(target) || !File.Exists(target) ||
                        !(target.EndsWith(".exe",StringComparison.OrdinalIgnoreCase)||target.EndsWith(".lnk",StringComparison.OrdinalIgnoreCase))))
                        throw new Refused("This installed entry has no launchable executable or shortcut.");
                    dynamic shell=Activator.CreateInstance(Type.GetTypeFromProgID("Shell.Application"));
                    try {shell.ShellExecute(target,url==null?"":"\""+url+"\"","","open",front?1:4);}
                    finally{Marshal.FinalReleaseComObject(shell);}
                }
                if(!front){Thread.Sleep(180);guard.Restore();}
                return new Result().Say((front?"Requested a foreground launch.":"Requested a background launch.")+guard.Note);
                }
            }
        }
    }
}
