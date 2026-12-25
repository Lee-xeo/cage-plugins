using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using Map = System.Collections.Generic.Dictionary<string,object>;

namespace ComputerUse {
    internal static partial class Controller {
        static readonly ConcurrentDictionary<string,Session> sessions=new ConcurrentDictionary<string,Session>();
        static void PruneSessions() {
            foreach(var pair in sessions) {
                var session=pair.Value;
                if(session.Pid==0)continue;
                var current=Native.Identify(session.Pid);
                if(current!=null && current.Key==pair.Key)continue;
                ((ICollection<KeyValuePair<string,Session>>)sessions).Remove(pair);
            }
        }
        internal sealed class SessionLease : IDisposable {
            internal readonly Session Value;
            internal SessionLease(App app) {
                string key=app.Pid==0 ? app.GrantKey : app.Key;
                for(;;) {
                    StopControl.Check();
                    var candidate=sessions.GetOrAdd(key,k=>new Session(app.Pid));
                    if(!Monitor.TryEnter(candidate,50)) continue;
                    try {
                        Session latest;
                        if(sessions.TryGetValue(key,out latest) && latest==candidate) {
                            CallDeadline.RetireOnTimeout(() => sessions.TryUpdate(key,new Session(app.Pid),candidate));
                            Value=candidate;
                            return;
                        }
                    } finally {if(Value==null)Monitor.Exit(candidate);}
                }
            }
            public void Dispose() {
                try {CallDeadline.RetireOnTimeout(null);}
                finally {Monitor.Exit(Value);}
            }
        }
        internal static Result Run(string name,Map args) {
            Native.Dpi();
            PruneSessions();
            if(name=="list_apps")return List(args);
            StopControl.Check();
            string cursor=Activity.CursorName(args,null);
            if(name=="open_app")return Launch.Open(args);
            if(name=="read_clipboard" || name=="write_clipboard")
                using(new Activity(cursor,"Clipboard",name,System.Windows.Forms.Cursor.Position))
                    return new Result().Say(name=="read_clipboard"?Board.Read():Board.Write(Actions.Text(args,true)));
            if(name=="app_batch") return Batch(args);
            string wanted=args.Str("app");
            if(Protection.Named(wanted,wanted))throw new Refused("This application is protected.");
            var apps=Native.Running(false);
            var guard=Access.Guard;
            var app=App.Find(apps.Where(candidate=>!guard.AppProtected(candidate)).ToList(),wanted);
            if(app==null) throw new Refused("The application has no visible window.");
            using(var lease=new SessionLease(app)) {
                var session=lease.Value;
                StopControl.Check();
                IntPtr target;
                if(name=="app_state")target=args.ContainsKey("inside") ? session.Pick(app,args,false).Window : Session.Choose(app,args);
                else {
                    var hinted=session.Hint(args);
                    target=hinted!=null && app.Owns(hinted.Window) ? hinted.Window : app.Windows[0];
                }
                Access.Admit(app,target);StopControl.Check();
                if(name=="app_state") {
                    var h=target;
                    Access.Verify(app,name,args,h,null);
                    StopControl.Check();
                    var frame=Native.Frame(h);
                    using(new Activity(cursor,app.DisplayName,name,new System.Drawing.Point(frame.Left+18,frame.Top+30),h))return session.State(app,args);
                }
                bool coords=name=="app_click" && !args.ContainsKey("element");
                var v=session.Pick(app,args,coords || (name=="app_drag" && (!args.ContainsKey("from_element") || !args.ContainsKey("to_element"))));
                Access.Verify(app,name,args,v.Window,v);
                if(args.Flag("foreground") && Native.GetForegroundWindow()!=v.Window) throw new Refused("Place this window in front first.");
                UiNode n=null;
                if(args.ContainsKey("element")) n=Actions.Target(v,args);
                if(coords) n=Actions.Hit(v,Actions.ScreenPoint(v,args,""));
                if(n!=null) Actions.InWindow(app,v,n.Element);
                string message;
                var foreground=new ForegroundGuard(app,v.Window,!args.Flag("foreground"));
                var pos=new System.Drawing.Point(v.Frame.Left+18,v.Frame.Top+30);
                if(name=="app_drag")pos=WindowInput.Location(v,args,"from_");
                else if(coords)pos=WindowInput.Location(v,args,"");
                else if(n!=null && !n.Box.IsEmpty && !n.Offscreen)pos=new System.Drawing.Point((int)(n.Box.Left+n.Box.Width/2),(int)(n.Box.Top+n.Box.Height/2));
                else if(name=="app_scroll")pos=new System.Drawing.Point(v.Frame.Left+v.Frame.Width/2,v.Frame.Top+v.Frame.Height/2);
                try {using(new Activity(cursor,app.DisplayName,name,pos,v.Window))using(var input=new WindowInput(app,v,args.Flag("foreground"))) {
                    StopControl.Check();
                    switch(name) {
                    case "app_click":
                        bool plain=args.Str("button","left")=="left" && args.Int("count",1,1,3)==1 && args.Number("duration",0,0,10)==0 && args.Items("modifiers").Length==0;
                        string via=plain && !args.Flag("foreground") && n!=null ? Actions.Click(n.Element) : null;
                        message=via==null?input.Pointer(args,false):"Clicked through "+via+".";break;
                    case "app_drag":message=input.Pointer(args,true);break;
                    case "app_key":message=input.Keys(args);break;
                    case "app_type":
                        if(n==null)n=v.Focused();
                        if(n!=null)Actions.InWindow(app,v,n.Element);
                        string words=Actions.Text(args);
                        if(n!=null && !args.Flag("foreground") && Actions.TypeValue(n.Element,words,v.SelectedTextElement==n.Number))
                            message="Typed into the specified field.";
                        else message=input.Type(n,words);
                        break;
                    case "app_paste":
                        if(n==null)n=v.Focused();
                        if(n!=null)Actions.InWindow(app,v,n.Element);
                        message=Board.Paste(input,n,args,n!=null && v.SelectedTextElement==n.Number);break;
                    case "app_set_value":
                        Actions.Set(v,Actions.Target(v,args).Element,args);v.SelectedTextElement=0;message="Set the requested attribute.";break;
                    case "app_select_text":
                        n=Actions.Target(v,args);Actions.SelectText(n.Element,args);v.SelectedTextElement=n.Number;message="Updated the text selection.";break;
                    case "app_scroll":
                        message=!args.Flag("foreground") && Actions.Scroll(v,n,args)?"Scrolled the target area.":input.Scroll(args,n);break;
                    case "app_action": message=Actions.Action(Actions.Target(v,args).Element,args.Str("action"));break;
                    case "app_menu": message=Actions.Menu(v,args);break;
                    default: throw new Refused("This action is unavailable in this build.");
                    }
                    session.Acted=DateTime.UtcNow;
                }} finally {foreground.Restore();}
                return new Result().Say(message+foreground.Note);
            }
        }
        static Result Batch(Map a) {
            var steps=a.Items("steps");
            if(steps==null || steps.Length<1 || steps.Length>20) throw new Refused("A batch contains 1 to 20 steps.");
            var report=new List<string>();
            Map lastPicture=null;
            bool failed=false;
            foreach(object step in steps) {
                var spec=step as Map;
                string name=spec==null ? null : spec.Get("tool") as string;
                var args=spec==null ? null : spec.Get("arguments") as Map;
                Result r;
                if(name==null || name=="app_batch" || (spec.Get("arguments")!=null && args==null)) r=Result.Failed("Invalid batch step.");
                else if(name=="wait") {
                    double sec=(args??new Map()).Number("seconds",1,0,10);
                    using(new Activity(Activity.CursorName(a,null),"",name,System.Windows.Forms.Cursor.Position))
                        StopControl.Wait((int)(sec*1000));
                    r=new Result().Say("Waited.");
                } else {
                    var inherited=args==null?new Map():new Map(args);
                    if(!inherited.ContainsKey("cursor") && a.ContainsKey("cursor"))inherited["cursor"]=a["cursor"];
                    r=Server.Call(name,inherited);
                }
                foreach(var part in r.content) if((string)part["type"]=="image") lastPicture=part;
                string words=String.Join("\n",r.content.Where(p=>(string)p["type"]=="text").Select(p=>(string)p["text"]));
                report.Add((report.Count+1)+". "+name+": "+words);
                if(r.isError) {failed=true;report.Add("Stopped here.");break;}
            }
            string output=String.Join("\n",report);
            var result=failed ? Result.Failed(output) : new Result().Say(output);
            if(lastPicture!=null) result.content.Insert(0,lastPicture);
            return result;
        }
        static Result List(Map a) {
            string query=a.Str("query","");
            var rows=new List<string>();
            var guard=Access.Guard;
            var rules=Access.Policy;var grants=Access.Permissions;
            var apps=Native.Running(a.Flag("all")).Where(candidate=>!guard.AppProtected(candidate)).ToList();
            foreach(var app in apps) {
                if(!Tools.Has(app.DisplayName+" "+app.Exe+" "+app.Id+" "+app.Pid,query)) continue;
                rows.Add(app.DisplayName+" | "+(app.Id.Length==0 ? app.Exe : app.Id)+" | pid "+app.Pid+" | "+app.Windows.Count+" window(s) | "+
                    (app.Windows.Contains(Native.GetForegroundWindow()) ? "front" : "background")+
                    (app.Windows.All(w=>!Native.IsWindowVisible(w)) ? " | hidden" : "")+" | "+Access.Status(app,rules,grants));
            }
            if(a.Flag("installed")) {
                var seen=new HashSet<string>(apps.SelectMany(app=>new[]{app.Id,app.Path}),StringComparer.OrdinalIgnoreCase);
                foreach(var item in Catalog.All()) {
                    if(Protection.InstalledProtected(item))continue;
                    string id=String.IsNullOrEmpty(item.Id) ? item.File : item.Id;
                    var installed=item.Identity();
                    if(!seen.Contains(id) && Tools.Has(installed.DisplayName+" "+item.Name+" "+id+" "+item.Exe,query)) {
                        seen.Add(id);
                        rows.Add(installed.DisplayName+" | "+id+" | installed | "+Access.Status(installed,rules,grants));
                    }
                }
            }
            return new Result().Say(rows.Count==0 ? "(no matching apps)" : String.Join("\n",rows));
        }
    }
}
