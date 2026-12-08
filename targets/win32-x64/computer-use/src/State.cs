using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Linq;
using System.Threading;
using System.Windows.Automation;
using Map = System.Collections.Generic.Dictionary<string,object>;
using A = System.Windows.Automation.AutomationElement;

namespace ComputerUse {
    internal sealed class UiNode {
        internal A Element;
        internal int Number, Parent, Depth;
        internal bool Offscreen, Password;
        internal string Role, Name, Id, Value, Flags;
        internal System.Windows.Rect Box;
        internal string Line(View view) {
            string at="";
            if (!Box.IsEmpty && Box.Width>0 && Box.Height>0 && view.Frame.Width>0 && view.Frame.Height>0) {
                var size=Native.PictureSize(view.Frame);
                int x=(int)Math.Round((Box.X+Box.Width/2-view.Frame.Left)*size.Width/view.Frame.Width);
                int y=(int)Math.Round((Box.Y+Box.Height/2-view.Frame.Top)*size.Height/view.Frame.Height);
                at=" @ "+x+","+y;
            }
            return new string(' ',Depth*2)+"["+Number+"] "+Role+" "+Tools.OneLine(Name)+
                (Id.Length==0 ? "" : " id="+Tools.OneLine(Id))+(Value.Length==0 ? "" : " value="+Tools.OneLine(Value))+Flags+at;
        }
    }

    internal sealed class View {
        static int nextNumber, nextSnapshot;
        internal IntPtr Window;
        internal Rectangle Frame;
        internal string Snapshot;
        internal int SelectedTextElement {get;set;}
        internal Dictionary<int,UiNode> Nodes = new Dictionary<int,UiNode>();
        internal List<UiNode> Order = new List<UiNode>();
        Dictionary<string,int> identities=new Dictionary<string,int>();
        Dictionary<int,string> previous;
        internal bool Limited;
        static readonly AutomationProperty[] properties={A.RuntimeIdProperty,A.ProcessIdProperty,A.NameProperty,A.AutomationIdProperty,
            A.ControlTypeProperty,A.BoundingRectangleProperty,A.HasKeyboardFocusProperty,A.IsEnabledProperty,A.IsOffscreenProperty,
            A.IsPasswordProperty,ValuePattern.ValueProperty,RangeValuePattern.ValueProperty,TogglePattern.ToggleStateProperty,
            SelectionItemPattern.IsSelectedProperty,ExpandCollapsePattern.ExpandCollapseStateProperty};
        internal static T Pattern<T>(A e,AutomationPattern pattern) where T:class {
            object obj;
            return e.TryGetCurrentPattern(pattern,out obj) ? obj as T : null;
        }
        static object Prop(A e,AutomationProperty p) {
            object v=e.GetCachedPropertyValue(p,true);
            return v==A.NotSupported ? null : v;
        }
        internal void Refresh(bool inside) {
            var cache=new CacheRequest { TreeScope=TreeScope.Subtree, TreeFilter=Automation.ControlViewCondition };
            foreach(var p in properties) cache.Add(p);
            A root;
            using(cache.Activate()) root=A.FromHandle(Window);
            var nodes=new Dictionary<int,UiNode>();
            var keys=new Dictionary<string,int>();
            var ordered=new List<UiNode>();
            var stack=new Stack<Tuple<A,int,int>>();
            stack.Push(Tuple.Create(root,0,0));
            var clock=Stopwatch.StartNew();
            Limited=false;
            while(stack.Count>0) {
                if(nodes.Count>=5000 || clock.ElapsedMilliseconds>12000) { Limited=true; break; }
                var item=stack.Pop(); A el=item.Item1;
                int[] rid=Prop(el,A.RuntimeIdProperty) as int[] ?? el.GetRuntimeId();
                string key=rid==null ? null : String.Join(".",rid);
                int number;
                if(key==null || !identities.TryGetValue(key,out number)) number=Interlocked.Increment(ref nextNumber);
                if(key!=null) keys[key]=number;
                var c=el.Cached;
                bool secret=c.IsPassword;
                string role=c.ControlType.ProgrammaticName.Replace("ControlType.","");
                string value=secret ? "" : Prop(el,ValuePattern.ValueProperty) as string ?? "";
                if(!secret && value.Length==0 && (role=="Edit" || role=="Document")) {
                    try {
                        var tp=Pattern<TextPattern>(el,TextPattern.Pattern);
                        if(tp!=null) value=tp.DocumentRange.GetText(600) ?? "";
                    } catch(InvalidOperationException) { }
                }
                var flags=new List<string>();
                if(secret) flags.Add("password");
                if(!c.IsEnabled) flags.Add("disabled");
                if(c.HasKeyboardFocus) flags.Add("focused");
                foreach(var p in new[]{TogglePattern.ToggleStateProperty,SelectionItemPattern.IsSelectedProperty,
                                       ExpandCollapsePattern.ExpandCollapseStateProperty,RangeValuePattern.ValueProperty}) {
                    object v=Prop(el,p);
                    if(v!=null) flags.Add(p.ProgrammaticName.Split('.').Last().Replace("Property","")+"="+v);
                }
                var node=new UiNode {Element=el, Number=number, Depth=item.Item3, Parent=item.Item2, Role=role, Password=secret,
                    Name=secret ? "" : Tools.Clip(c.Name,400), Id=c.AutomationId??"", Value=Tools.Clip(value,600),
                    Box=c.BoundingRectangle, Offscreen=c.IsOffscreen, Flags=flags.Count>0 ? " "+String.Join(" ",flags) : ""};
                nodes[number]=node; ordered.Add(node);
                if(secret) continue;
                var children=el.CachedChildren;
                if(children==null) continue;
                if(item.Item3>=64 || children.Count>400) Limited=true;
                if(item.Item3<64)
                    for(int i=Math.Min(400,children.Count)-1;i>=0;i--) stack.Push(Tuple.Create(children[i],number,item.Item3+1));
            }
            var frame=Native.Frame(Window);
            if(!inside || Frame!=frame || Snapshot==null) Snapshot="s"+Interlocked.Increment(ref nextSnapshot);
            Nodes=nodes; Order=ordered; identities=keys; Frame=frame;
        }
        internal UiNode Node(int id) {
            UiNode n;
            if(!Nodes.TryGetValue(id,out n) || n.Element.Current.ProcessId==0)
                throw new Refused("The element has gone. Read the window again.");
            return n;
        }
        internal List<string> Listing(string query,int inside,int limit,bool full) {
            var branch=new HashSet<int>();
            var rows=new Dictionary<int,string>();
            var order=new List<int>();
            if(inside!=0) Node(inside);
            foreach(var n in Order) {
                if(inside!=0 && n.Number!=inside && !branch.Contains(n.Parent)) continue;
                branch.Add(n.Number);
                if(query!=null ? !Tools.Has(n.Name+" "+n.Id+" "+n.Value+" "+n.Role,query) : inside==0 && n.Offscreen) continue;
                rows[n.Number]=n.Line(this); order.Add(n.Number);
                if(order.Count==limit) break;
            }
            if(query!=null || inside!=0) return order.Count==0 ? new List<string>{"(no matches)"} : order.Select(id=>rows[id]).ToList();
            var before=previous;
            previous=rows;
            if(before!=null && !full) {
                var delta=new List<string>();
                foreach(int id in order) {
                    string old;
                    if(!before.TryGetValue(id,out old)) delta.Add("+ "+rows[id].TrimStart());
                    else if(old!=rows[id]) delta.Add("~ "+rows[id].TrimStart());
                }
                foreach(var pair in before) if(!rows.ContainsKey(pair.Key)) delta.Add("- "+Tools.Clip(pair.Value.TrimStart(),120));
                if(delta.Count<=Math.Max(12,rows.Count/2)) {
                    if(delta.Count==0) delta.Add("(nothing changed)");
                    delta.Insert(0,"Changes since the previous listing:"); return delta;
                }
            }
            return order.Select(id=>rows[id]).ToList();
        }
    }

    internal sealed class Session {
        internal readonly Dictionary<IntPtr,View> Windows=new Dictionary<IntPtr,View>();
        internal View Last;
        internal DateTime Acted = DateTime.MinValue;
        internal View Pick(App app,Map a,bool coordinates) {
            var live=Windows.Values.Where(v=>app.Owns(v.Window)).ToList();
            string snapshot=a.Str("snapshot");
            if(snapshot!=null) return live.FirstOrDefault(v=>v.Snapshot==snapshot) ?? Missing("The snapshot has expired. Read the window again.");
            if(coordinates && live.Count>1) throw new Refused("Specify the snapshot for these coordinates.");
            var ids=new[]{"element","inside","from_element","to_element"}.Where(a.ContainsKey).Select(k=>a.Int(k,0,1,Int32.MaxValue)).ToArray();
            if(ids.Length>0) return live.FirstOrDefault(v=>ids.All(v.Nodes.ContainsKey)) ?? Missing("The element numbers do not belong to a current window.");
            return live.Contains(Last) ? Last : Missing("Read the target window with app_state first.");
        }
        static View Missing(string s) { throw new Refused(s); }
        internal static IntPtr Choose(App app,Map a) {
            if(a.ContainsKey("window")) return app.Windows[a.Int("window",0,0,app.Windows.Count-1)];
            string title=a.Str("window_title");
            if(title!=null) {
                var h=app.Windows.FirstOrDefault(w=>Tools.Has(Native.Title(w),title));
                if(h==IntPtr.Zero) throw new Refused("No window title matches.");
                return h;
            }
            return app.Windows[0];
        }
        internal Result State(App app,Map a) {
            int inside=a.Int("inside",0,1,Int32.MaxValue), limit=a.Int("limit",250,20,800);
            string query=a.Str("query");
            if(query!=null && String.IsNullOrWhiteSpace(query)) throw new Refused("query must contain text.");
            IntPtr h=inside!=0 ? Pick(app,a,false).Window : Choose(app,a);
            if(!app.Owns(h)) throw new Refused("The window has closed.");
            int pause=(int)Math.Max(0,Math.Min(800,(Acted.AddMilliseconds(800)-DateTime.UtcNow).TotalMilliseconds));
            if(pause>0) StopControl.Wait(pause);
            foreach(var dead in Windows.Keys.Where(w=>!app.Owns(w)).ToArray()) Windows.Remove(dead);
            View view;
            if(!Windows.TryGetValue(h,out view)) Windows[h]=view=new View {Window=h};
            view.Refresh(inside!=0);
            Last=view;
            var size=Native.PictureSize(view.Frame);
            var lines=new List<string> {app.DisplayName+", pid "+app.Pid+(h==Native.GetForegroundWindow() ? ", in front." : ", in the background."),
                "Windows: "+String.Join(" | ",app.Windows.Select((w,i)=>i+" "+Tools.OneLine(Native.Title(w))+(w==h ? " *" : ""))),
                "Window "+size.Width+"x"+size.Height+" pixels (snapshot "+view.Snapshot+")."};
            var result=new Result();
            if(a.Flag("screenshot",inside==0)) {
                try { result.Picture(Native.Capture(h,view.Frame)); } catch(Refused e) { lines.Add("No picture: "+e.Message); }
            }
            lines.AddRange(view.Listing(query,inside,limit,a.Flag("full")));
            if(view.Limited) lines.Add("The tree reached its traversal limit.");
            return result.Say(String.Join("\n",lines));
        }
    }
}
