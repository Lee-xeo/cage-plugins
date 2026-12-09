using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using Map = System.Collections.Generic.Dictionary<string,object>;

namespace ComputerUse {
    internal static partial class Native {
        [StructLayout(LayoutKind.Sequential,CharSet=CharSet.Unicode)] struct ProcessEntry {
            internal uint size,usage,pid; internal UIntPtr heap;
            internal uint module,threads,parent; internal int priority;internal uint flags;
            [MarshalAs(UnmanagedType.ByValTStr,SizeConst=260)] internal string image;
        }
        [DllImport("kernel32",SetLastError=true)] static extern IntPtr CreateToolhelp32Snapshot(uint flags,uint pid);
        [DllImport("kernel32",CharSet=CharSet.Unicode)] static extern bool Process32First(IntPtr snapshot,ref ProcessEntry e);
        [DllImport("kernel32",CharSet=CharSet.Unicode)] static extern bool Process32Next(IntPtr snapshot,ref ProcessEntry e);
        [DllImport("user32",CharSet=CharSet.Unicode)] internal static extern IntPtr GetProp(IntPtr window,string name);
        [DllImport("user32",CharSet=CharSet.Unicode)] internal static extern bool SetProp(IntPtr window,string name,IntPtr value);
        [DllImport("kernel32")] internal static extern ushort GetUserDefaultUILanguage();
        internal static Dictionary<int,Tuple<int,string>> Parents() {
            var list=new Dictionary<int,Tuple<int,string>>();
            IntPtr h=CreateToolhelp32Snapshot(2,0);
            if(h==new IntPtr(-1)) throw new Refused("The process ownership information is unavailable.");
            try {
                var e=new ProcessEntry {size=(uint)Marshal.SizeOf(typeof(ProcessEntry))};
                if(!Process32First(h,ref e)) throw new Refused("The process ownership information is unavailable.");
                do {list[(int)e.pid]=Tuple.Create((int)e.parent,e.image);}while(Process32Next(h,ref e));
            } finally {CloseHandle(h);}
            return list;
        }
    }

    internal sealed class Rules {
        internal string[] Click, Block;
        internal Dictionary<string,string[]> Guard=new Dictionary<string,string[]>(StringComparer.OrdinalIgnoreCase);
        static string[] Strings(object value) {
            var a=value as IList;
            if(a==null || a.Cast<object>().Any(o=>!(o is string)||String.IsNullOrWhiteSpace((string)o)))
                throw new FormatException();
            return a.Cast<string>().ToArray();
        }
        internal static Rules Read() {
            try {
                var d=Server.Json().Deserialize<Map>(File.ReadAllText(Path.Combine(Server.Root,"policy.json")));
                var r=new Rules {Click=Strings(d["click_only"]),Block=Strings(d["blocked"])};
                foreach(var p in (Map)d["guarded_windows"]) r.Guard[p.Key]=Strings(p.Value);
                return r;
            } catch(Exception) {throw new Refused("The application policy is missing or unreadable.");}
        }
        internal static bool Matches(string value,string pattern) {
            if(String.IsNullOrEmpty(value))return false;
            return pattern.EndsWith("*",StringComparison.Ordinal) ?
                value.StartsWith(pattern.Substring(0,pattern.Length-1),StringComparison.OrdinalIgnoreCase) :
                String.Equals(value,pattern,StringComparison.OrdinalIgnoreCase);
        }
        internal static bool Match(App app,string rule) {return Matches(app.Exe,rule)||Matches(app.Id,rule);}
        internal string Access(App app) {
            if(Block.Any(r=>Match(app,r)))return "blocked";
            if(Click.Any(r=>Match(app,r)) || (Tools.Has(app.Path,"\\JetBrains\\") && app.Exe.EndsWith("64.exe",StringComparison.OrdinalIgnoreCase)))
                return "click_only";
            return "full";
        }
        internal bool Guarded(App app,IntPtr hwnd,View v) {
            string title=Native.Title(hwnd);
            foreach(var rule in Guard) {
                if(!Match(app,rule.Key))continue;
                if(rule.Value.Any(word=>word=="*"||Tools.Has(title,word)))return true;
                // Packaged Settings may only put the generic app name in its native title.
                if(app.Exe.Equals("SystemSettings.exe",StringComparison.OrdinalIgnoreCase) && v!=null) {
                    var root=System.Windows.Automation.AutomationElement.FromHandle(hwnd);
                    string page=root.Current.Name ?? "";
                    if(rule.Value.Any(word=>Tools.Has(page,word)))return true;
                    var headings=root.FindAll(System.Windows.Automation.TreeScope.Descendants,
                        new System.Windows.Automation.PropertyCondition(System.Windows.Automation.AutomationElement.ControlTypeProperty,
                            System.Windows.Automation.ControlType.Header));
                    foreach(System.Windows.Automation.AutomationElement heading in headings)
                        if(!heading.Current.IsOffscreen && rule.Value.Any(word=>Tools.Has(heading.Current.Name??"",word)))return true;
                }
            }
            return false;
        }
    }

    internal sealed class Protection {
        // Internal process identifiers, never presented as tool descriptions or results.
        static readonly string[] hostImages={"Cage.exe","cage-workbench.exe","cage-desktop.exe"};
        static readonly string[] protectedImages={"consent.exe","CredentialUIBroker.exe",
            "LogonUI.exe","SecHealthUI.exe","SecurityHealthHost.exe","WindowsSecurity.exe","winlogon.exe","csrss.exe"};
        internal const string ConsentMark="ComputerUse.PhysicalConsent";
        static readonly int self=Process.GetCurrentProcess().Id;
        readonly Dictionary<int,Tuple<int,string>> parents=Native.Parents();
        readonly Dictionary<int,bool> cache=new Dictionary<int,bool>();
        internal static bool Named(string exe,string id) {
            return hostImages.Contains(exe,StringComparer.OrdinalIgnoreCase) || protectedImages.Contains(exe,StringComparer.OrdinalIgnoreCase) ||
                (id??"").StartsWith("Microsoft.SecHealthUI",StringComparison.OrdinalIgnoreCase) ||
                (id??"").StartsWith("Microsoft.Windows.SecHealthUI",StringComparison.OrdinalIgnoreCase);
        }
        internal bool ProcessProtected(int pid) {
            bool found;
            if(cache.TryGetValue(pid,out found))return found;
            var seen=new HashSet<int>();
            int p=pid;
            found=false;
            while(p>0 && seen.Add(p)) {
                Tuple<int,string> entry;
                if(p==self){found=true;break;}
                if(!parents.TryGetValue(p,out entry))break;
                if((p==pid && Named(entry.Item2,"")) || hostImages.Contains(entry.Item2,StringComparer.OrdinalIgnoreCase)){found=true;break;}
                p=entry.Item1;
            }
            cache[pid]=found;return found;
        }
        internal bool WindowProtected(IntPtr h) {
            var seen=new HashSet<IntPtr>();
            while(h!=IntPtr.Zero && seen.Add(h)) {
                int pid=Native.Pid(h);
                if(ProcessProtected(pid) || Native.GetProp(h,ConsentMark)!=IntPtr.Zero || Native.GetProp(h,IndicatorWindow.Mark)!=IntPtr.Zero)return true;
                Tuple<int,string> e;
                // A native confirmation can be a detached PowerShell-owned dialog.
                if(Native.Class(h)=="#32770" && parents.TryGetValue(pid,out e) &&
                    (e.Item2.Equals("powershell.exe",StringComparison.OrdinalIgnoreCase)||e.Item2.Equals("pwsh.exe",StringComparison.OrdinalIgnoreCase)))return true;
                h=Native.GetWindow(h,4);
            }
            return false;
        }
        internal bool AppProtected(App app) {
            return Named(app.Exe,app.Id) || ProcessProtected(app.Pid) || app.Windows.Any(WindowProtected);
        }
        internal static bool InstalledProtected(Installed item) {
            return Named(item.Exe,item.Id) || Named(item.Name+".exe",item.Id) ||
                hostImages.Concat(protectedImages).Any(e=>Rules.Matches(item.Id,e) || Rules.Matches(item.Id,Path.GetFileNameWithoutExtension(e)));
        }
    }

    internal sealed class Grants {
        internal HashSet<string> Always=new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        internal HashSet<string> Never=new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        internal static string FilePath {
            get {return Path.Combine(Environment.GetEnvironmentVariable("APPDATA")??Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
                                     "Computer Use","app-grants.json");}
        }
        static HashSet<string> ReadList(Map d,string key) {
            var list=d.Get(key) as IList;
            if(list==null || list.Cast<object>().Any(s=>!(s is string))) throw new FormatException();
            return new HashSet<string>(list.Cast<string>(),StringComparer.OrdinalIgnoreCase);
        }
        internal static Grants Read() {
            try {
                var d=Server.Json().Deserialize<Map>(File.ReadAllText(FilePath,Encoding.UTF8));
                return new Grants {Always=ReadList(d,"always"),Never=ReadList(d,"never")};
            } catch(FileNotFoundException) {return new Grants();}
            catch(DirectoryNotFoundException) {return new Grants();}
            catch(Exception) {throw new Refused("The saved application permissions are unreadable. Check the permissions file.");}
        }
        internal static void Record(string key,bool allow) {
            string path=FilePath;Directory.CreateDirectory(Path.GetDirectoryName(path));
            FileStream gate=null;
            for(int i=0;i<75 && gate==null;i++) {
                try {gate=new FileStream(path+".lock",FileMode.OpenOrCreate,FileAccess.ReadWrite,FileShare.None);}
                catch(IOException){Thread.Sleep(20);}
            }
            if(gate==null)throw new Refused("The application permissions file is busy.");
            using(gate) {
                Grants data=Read();
                (allow ? data.Never : data.Always).Remove(key);
                (allow ? data.Always : data.Never).Add(key);
                string tmp=path+"."+Guid.NewGuid().ToString("N")+".tmp";
                try {
                    byte[] bytes=new UTF8Encoding(false).GetBytes(Server.Json().Serialize(new {always=data.Always.OrderBy(k=>k).ToArray(),
                        never=data.Never.OrderBy(k=>k).ToArray()}));
                    using(var fs=new FileStream(tmp,FileMode.CreateNew,FileAccess.Write,FileShare.None)){fs.Write(bytes,0,bytes.Length);fs.Flush(true);}
                    if(File.Exists(path))File.Replace(tmp,path,null);else File.Move(tmp,path);
                } finally{if(File.Exists(tmp))File.Delete(tmp);}
            }
        }
    }

    internal static class Access {
        internal sealed class Snapshot : IDisposable {
            readonly Snapshot previous;
            internal Protection Guard;
            internal Rules Rules;
            internal Grants Grants;
            internal Snapshot() {previous=current;current=this;}
            public void Dispose() {current=previous;}
        }
        [ThreadStatic] static Snapshot current;
        internal static Protection Guard {
            get {return current==null ? new Protection() : current.Guard ?? (current.Guard=new Protection());}
        }
        internal static Rules Policy {
            get {return current==null ? Rules.Read() : current.Rules ?? (current.Rules=Rules.Read());}
        }
        internal static Grants Permissions {
            get {return current==null ? Grants.Read() : current.Grants ?? (current.Grants=Grants.Read());}
        }
        static readonly object promptGate=new object(), hoursGate=new object();
        static readonly Dictionary<string,long> hours=new Dictionary<string,long>(StringComparer.OrdinalIgnoreCase);
        internal static string ConsentState(string key,Grants d) {
            if(d.Never.Contains(key))return "refused_by_user";
            if(d.Always.Contains(key))return "granted";
            lock(hoursGate) {
                long expiry;
                if(hours.TryGetValue(key,out expiry)) {
                    if(Stopwatch.GetTimestamp()<expiry)return "granted";
                    hours.Remove(key);
                }
            }
            return "ask_first";
        }
        internal static string Status(App app,Rules rules,Grants grants) {
            string mode=rules.Access(app);
            if(mode=="blocked")return mode;
            string state=ConsentState(app.GrantKey,grants);
            return state=="granted" ? mode : state;
        }
        internal static void Admit(App app,IntPtr target) {
            if(Guard.AppProtected(app) || Policy.Access(app)=="blocked") throw new Refused("This application is protected.");
            string key=app.GrantKey;
            var grants=Permissions;
            string state=ConsentState(key,grants);
            if(state=="ask_first")lock(promptGate) {
                StopControl.Check();
                state=ConsentState(key,grants);
                if(state=="ask_first") {
                    var answer=CallDeadline.AwaitUser(() => ConsentDialog.Ask(app.DisplayName,app.Id.Length>0 ? app.Id : app.Path,target));
                    StopControl.Check();
                    if(answer==ConsentAnswer.None)throw new Refused("No physical approval was received. Ask the user before continuing.");
                    if(answer==ConsentAnswer.Hour)lock(hoursGate)hours[key]=Stopwatch.GetTimestamp()+3600L*Stopwatch.Frequency;
                    else {
                        bool allow=answer==ConsentAnswer.Always;
                        Grants.Record(key,allow);
                        (allow ? grants.Always : grants.Never).Add(key);
                    }
                    state=ConsentState(key,grants);
                }
            }
            if(state!="granted")throw new Refused("The user denied permission for this application.");
        }
        internal static void Verify(App app,string name,Map a,IntPtr hwnd,View view) {
            var protection=Guard;
            if(!app.Owns(hwnd) || protection.AppProtected(app))throw new Refused("The selected window is unavailable or protected.");
            var rules=Policy;
            string mode=Status(app,rules,Permissions);
            if(mode=="blocked" || mode=="refused_by_user" || mode=="ask_first")throw new Refused("This application is not authorized.");
            if(name=="app_state" || (name=="app_action" && a.Get("action")==null) ||
                (name=="app_menu" && a.Items("path").Length==0))return;
            if(mode=="click_only" && name!="app_scroll" && !(name=="app_click" && a.Str("button","left")=="left" && a.Items("modifiers").Length==0))
                throw new Refused("This application allows only viewing, left clicks and scrolling.");
            if(rules.Guarded(app,hwnd,view))throw new Refused("This settings window is read-only.");
        }
    }
}
