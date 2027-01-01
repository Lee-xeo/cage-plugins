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
        internal INativeElement NativeElement;
        internal IntPtr ScopeWindow;
        internal int[] RuntimeId;
        internal int Number, Parent, Depth;
        internal bool Offscreen, Password, Focused;
        internal string Role, Name, Id, Value, Flags;
        internal System.Windows.Rect Box;
        internal string Line(View view,int depth) {
            string at="";
            if (!Box.IsEmpty && Box.Width>0 && Box.Height>0 && view.Frame.Width>0 && view.Frame.Height>0) {
                var size=view.ImageSize;
                // Within the picture, as coordinate actions take them: a control on the right or bottom edge rounds to the last pixel.
                int x=Math.Max(0,Math.Min(size.Width-1,(int)Math.Round((Box.X+Box.Width/2-view.Frame.Left)*size.Width/view.Frame.Width)));
                int y=Math.Max(0,Math.Min(size.Height-1,(int)Math.Round((Box.Y+Box.Height/2-view.Frame.Top)*size.Height/view.Frame.Height)));
                at=" @ "+x+","+y;
            }
            return new string(' ',depth*2)+"["+Number+"] "+Role+" "+Tools.OneLine(Name)+
                (String.IsNullOrWhiteSpace(Name) && Id.Length>0 && Id.Length<=60 ? " id="+Tools.OneLine(Id) : "")+
                (Value.Length==0 ? "" : " value="+Tools.OneLine(Value))+Flags+at;
        }
    }

    internal sealed class View {
        static int nextNumber, nextSnapshot;
        internal IntPtr Window;
        internal Rectangle Frame;
        internal Size ImageSize;
        internal string Snapshot;
        internal void RenewSnapshot() {Snapshot="s"+Interlocked.Increment(ref nextSnapshot);}
        internal int SelectedTextElement {get;set;}
        internal long LastUsed;
        internal Dictionary<int,UiNode> Nodes = new Dictionary<int,UiNode>();
        internal List<UiNode> Order = new List<UiNode>();
        Dictionary<string,int> identities=new Dictionary<string,int>();
        Dictionary<int,string> previous;
        internal bool Limited;
        internal bool ExplainedPositions;
        static readonly AutomationProperty[] properties={A.RuntimeIdProperty,A.ProcessIdProperty,A.NameProperty,A.AutomationIdProperty,
            A.ControlTypeProperty,A.NativeWindowHandleProperty,A.BoundingRectangleProperty,A.HasKeyboardFocusProperty,A.IsEnabledProperty,A.IsOffscreenProperty,
            A.IsPasswordProperty,ValuePattern.ValueProperty,RangeValuePattern.ValueProperty,TogglePattern.ToggleStateProperty,
            SelectionItemPattern.IsSelectedProperty,ExpandCollapsePattern.ExpandCollapseStateProperty};
        internal static T Pattern<T>(A e,AutomationPattern pattern) where T:class {
            object obj;
            bool found=e.TryGetCurrentPattern(pattern,out obj);
            StopControl.Check();
            return found ? obj as T : null;
        }
        static object Prop(A e,AutomationProperty p) {
            object v=e.GetCachedPropertyValue(p,true);
            return v==A.NotSupported ? null : v;
        }
        internal void Refresh() {
            using(CallDeadline.LimitStage(12000)) RefreshTree();
        }
        static void AppendBranch(ILookup<int,UiNode> children,int parent,List<UiNode> rows) {
            foreach(var child in children[parent]) {
                rows.Add(child);
                AppendBranch(children,child.Number,rows);
            }
        }
        void RefreshTree() {
            const int nodeBudget=5000;
            var clock=Stopwatch.StartNew();
            var cache=new CacheRequest { TreeScope=TreeScope.Element|TreeScope.Children, TreeFilter=Automation.ControlViewCondition };
            foreach(var p in properties) cache.Add(p);
            A root;
            using(cache.Activate()) root=A.FromHandle(Window);
            StopControl.Check();
            var nodes=new Dictionary<int,UiNode>();
            var keys=new Dictionary<string,int>();
            var ordered=new List<UiNode>();
            var pending=new Queue<Tuple<A,int,int>>();
            pending.Enqueue(Tuple.Create(root,0,0));
            Limited=false;
            while(pending.Count>0) {
                StopControl.Check();
                if(ordered.Count>=nodeBudget || clock.ElapsedMilliseconds>=11750) { Limited=true; break; }
                var item=pending.Dequeue(); A el=item.Item1;
                int[] rid=Prop(el,A.RuntimeIdProperty) as int[] ?? el.GetRuntimeId();
                string key=rid==null ? null : String.Join(".",rid);
                if(key!=null && keys.ContainsKey(key))continue;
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
                foreach(var p in new[]{TogglePattern.ToggleStateProperty,SelectionItemPattern.IsSelectedProperty,
                                       ExpandCollapsePattern.ExpandCollapseStateProperty,RangeValuePattern.ValueProperty}) {
                    object v=Prop(el,p);
                    if(v!=null) flags.Add(p.ProgrammaticName.Split('.').Last().Replace("Property","")+"="+v);
                }
                IntPtr scope=c.NativeWindowHandle!=0 ? new IntPtr(c.NativeWindowHandle) : item.Item2==0 ? Window : nodes[item.Item2].ScopeWindow;
                var node=new UiNode {Element=el, RuntimeId=rid, ScopeWindow=scope, Number=number, Depth=item.Item3, Parent=item.Item2, Role=role, Password=secret,
                    Name=secret ? "" : Tools.Clip(c.Name,400), Id=c.AutomationId??"", Value=Tools.Clip(value,600),
                    Box=c.BoundingRectangle, Offscreen=c.IsOffscreen, Focused=c.HasKeyboardFocus, Flags=flags.Count>0 ? " "+String.Join(" ",flags) : ""};
                nodes[number]=node; ordered.Add(node);
                BackgroundAutomation.Remember(node);
                if(secret)continue;
                int capacity=nodeBudget-ordered.Count-pending.Count;
                if(capacity<=0 || item.Item3>=64 || clock.ElapsedMilliseconds>=11750) {Limited=true;continue;}
                AutomationElementCollection children;
                try {children=(item.Item2==0 ? el : el.GetUpdatedCache(cache)).CachedChildren;}
                catch(ElementNotAvailableException) {continue;}
                if(children==null) continue;
                int count=Math.Min(400,Math.Min(capacity,children.Count));
                if(count<children.Count)Limited=true;
                for(int i=0;i<count;i++)pending.Enqueue(Tuple.Create(children[i],number,item.Item3+1));
            }
            var frame=Native.Frame(Window);
            if(Frame.Size!=frame.Size || Snapshot==null)RenewSnapshot();
            var displayOrder=new List<UiNode>(ordered.Count);
            AppendBranch(ordered.ToLookup(n=>n.Parent),0,displayOrder);
            Nodes=nodes; Order=displayOrder; identities=keys; Frame=frame; ImageSize=Native.PictureSize(frame);
        }
        internal UiNode Node(int id) {
            UiNode n;
            if(!Nodes.TryGetValue(id,out n) || n.Element.Current.ProcessId==0)
                throw new Refused("The element has gone. Read the window again.");
            return n;
        }
        internal UiNode Focused() {
            try {
                var focused=A.FocusedElement;
                var runtimeId=focused==null ? null : focused.GetRuntimeId();
                int id;
                UiNode node;
                return runtimeId!=null && identities.TryGetValue(String.Join(".",runtimeId),out id) &&
                    Nodes.TryGetValue(id,out node) ? node : null;
            } catch(ElementNotAvailableException) {return null;}
        }
        static readonly HashSet<string> TitleActions=new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
            "Minimize","Maximize","Close","Restore","MinimizeButton","MaximizeButton","CloseButton","RestoreButton",
            "Restore Down","最小化","最大化","关闭","还原","最小化按鈕","最大化按鈕","關閉","還原"
        };
        static readonly HashSet<string> ActionableRoles=new HashSet<string> {
            "Button","Edit","Document","MenuBar","MenuItem","ComboBox","CheckBox","ListItem","TreeItem","Hyperlink",
            "RadioButton","Slider","TabItem","SplitButton","Spinner","Calendar","DataItem"
        };
        bool TitleButton(UiNode n) {
            if(n.Role!="Button" || (!TitleActions.Contains(n.Id) && !TitleActions.Contains(n.Name)))return false;
            UiNode parent;
            if(Nodes.TryGetValue(n.Parent,out parent) && n.Id.StartsWith("view_",StringComparison.Ordinal) &&
                parent.Role=="Pane" && Order.Count(sibling=>sibling.Parent==n.Parent && sibling.Role=="Button" &&
                    (TitleActions.Contains(sibling.Id) || TitleActions.Contains(sibling.Name)))>=2)return true;
            for(int id=n.Parent;Nodes.TryGetValue(id,out parent);id=parent.Parent)
                if(parent.Role=="TitleBar")return true;
            return false;
        }
        bool RepeatedText(UiNode node) {
            UiNode parent;
            return node.Role=="Text" && !String.IsNullOrWhiteSpace(node.Name) &&
                Nodes.TryGetValue(node.Parent,out parent) && node.Name==parent.Name;
        }
        static List<string> FinishListing(List<string> rows,int remaining,int focused) {
            if(remaining>0)rows.Add(remaining+" more elements; use query or inside to see them.");
            if(focused!=0)rows.Add("Focused: ["+focused+"]");
            return rows;
        }
        internal List<string> Listing(string query,int inside,int limit,bool full,out bool fullTree) {
            fullTree=false;
            var branch=new HashSet<int>();
            var rows=new Dictionary<int,string>();
            var order=new List<int>();
            var indents=new Dictionary<int,int>();
            var scrollbarNodes=new HashSet<int>();
            bool filter=query==null && inside==0;
            bool hasOtherControls=filter && Order.Any(n=>!n.Offscreen && ActionableRoles.Contains(n.Role) && !TitleButton(n));
            int visible=0,focused=0;
            if(inside!=0) Node(inside);
            foreach(var n in Order) {
                if(inside!=0 && n.Number!=inside && !branch.Contains(n.Parent)) continue;
                branch.Add(n.Number);
                if(n.Focused)focused=n.Number;
                bool scrollbar=n.Role=="ScrollBar" || scrollbarNodes.Contains(n.Parent);
                if(scrollbar)scrollbarNodes.Add(n.Number);
                bool unnamedContainer=String.IsNullOrWhiteSpace(n.Name) && (n.Role=="Pane" || n.Role=="Group" || n.Role=="Custom");
                bool show=query!=null ? Tools.Has(n.Name+" "+n.Id+" "+n.Value+" "+n.Role,query) :
                    !filter || (!n.Offscreen && !scrollbar && !unnamedContainer && !RepeatedText(n) && !(hasOtherControls && TitleButton(n)));
                int depth;
                indents.TryGetValue(n.Parent,out depth);
                indents[n.Number]=show ? depth+1 : depth;
                if(!show)continue;
                visible++;
                if(order.Count==limit)continue;
                rows[n.Number]=n.Line(this,depth);order.Add(n.Number);
            }
            int remaining=visible-order.Count;
            if(query!=null || inside!=0) return FinishListing(order.Count==0 ? new List<string>{"(no matches)"} :
                order.Select(id=>rows[id]).ToList(),remaining,focused);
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
                    delta.Insert(0,"Changes since the previous listing:");
                    return FinishListing(delta,remaining,focused);
                }
            }
            fullTree=true;
            return FinishListing(order.Select(id=>rows[id]).ToList(),remaining,focused);
        }
    }

    internal sealed class Session {
        internal readonly int Pid;
        internal Session(int pid) {Pid=pid;}
        internal readonly Dictionary<IntPtr,View> Windows=new Dictionary<IntPtr,View>();
        internal View Last;
        long nextUse;
        internal DateTime Acted = DateTime.MinValue;
        void Prune(App app) {
            foreach(var hwnd in Windows.Keys.Where(w=>!app.Owns(w)).ToArray())Windows.Remove(hwnd);
            if(Last!=null && !Windows.ContainsKey(Last.Window))Last=null;
        }
        internal View Hint(Map args) {
            string snapshot=args.Get("snapshot") as string;
            if(snapshot!=null)return Windows.Values.FirstOrDefault(v=>v.Snapshot==snapshot);
            foreach(var key in new[]{"element","from_element","to_element"}) {
                object id=args.Get(key);
                if(id is int)return Windows.Values.FirstOrDefault(v=>v.Nodes.ContainsKey((int)id));
            }
            return Last;
        }
        View Use(View v) {v.LastUsed=++nextUse;return v;}
        internal View Pick(App app,Map a,bool coordinates) {
            Prune(app);
            var live=Windows.Values;
            string snapshot=a.Str("snapshot");
            if(snapshot!=null) return Use(live.FirstOrDefault(v=>v.Snapshot==snapshot) ?? Missing("The snapshot has expired. Read the window again."));
            if(coordinates && live.Count>1) throw new Refused("Specify the snapshot for these coordinates.");
            var ids=new[]{"element","inside","from_element","to_element"}.Where(a.ContainsKey).Select(k=>a.Int(k,0,1,Int32.MaxValue)).ToArray();
            if(ids.Length>0) return Use(live.FirstOrDefault(v=>ids.All(v.Nodes.ContainsKey)) ?? Missing("The element numbers do not belong to a current window."));
            return Last!=null ? Use(Last) : Missing("Read the target window with app_state first.");
        }
        static View Missing(string s) { throw new Refused(s); }
        static bool Busy(IntPtr hwnd,View previous) {
            if(Native.BusyCursor(hwnd))return true;
            if(previous==null)return false;
            try {
                var root=previous.Order.FirstOrDefault();
                if(root!=null && !root.Flags.Contains("disabled") && !root.Element.Current.IsEnabled)return true;
                foreach(var node in previous.Order.Where(n=>n.Role=="ProgressBar" && !n.Offscreen)) {
                    if(node.Element.Current.IsOffscreen)continue;
                    var progress=View.Pattern<RangeValuePattern>(node.Element,RangeValuePattern.Pattern);
                    if(progress==null || progress.Current.Value<progress.Current.Maximum)return true;
                }
            } catch(ElementNotAvailableException) { }
            return false;
        }
        static string Settle(IntPtr hwnd,View previous) {
            var elapsed=Stopwatch.StartNew();
            bool ready=Native.WindowReady(hwnd,1000);
            StopControl.Wait(100);
            var busyTime=Stopwatch.StartNew();
            while(!ready || Busy(hwnd,previous)) {
                long remaining=5000-busyTime.ElapsedMilliseconds;
                if(remaining<=0)return "Waited "+elapsed.ElapsedMilliseconds+" ms; the window still appeared busy.";
                StopControl.Wait((int)Math.Min(100,remaining));
                remaining=5000-busyTime.ElapsedMilliseconds;
                if(remaining>0)ready=Native.WindowReady(hwnd,(uint)Math.Min(200,remaining));
            }
            return "Waited "+elapsed.ElapsedMilliseconds+" ms for the window to settle.";
        }
        View ForWindow(IntPtr h) {
            View view;
            if(!Windows.TryGetValue(h,out view)) {
                if(Windows.Count>=8) {
                    var stale=Windows.Values.OrderBy(v=>v.LastUsed).First(v=>v!=Last);
                    Windows.Remove(stale.Window);
                }
                Windows[h]=view=new View {Window=h};
            }
            view.Refresh();
            return Use(view);
        }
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
            bool? screenshot=a.Get("screenshot")==null ? (bool?)null : a.Flag("screenshot");
            if(query!=null && String.IsNullOrWhiteSpace(query)) throw new Refused("query must contain text.");
            IntPtr h=inside!=0 ? Pick(app,a,false).Window : Choose(app,a);
            if(!app.Owns(h)) throw new Refused("The window has closed.");
            Prune(app);
            string waited=null;
            if(Acted!=DateTime.MinValue) {
                View before;
                Windows.TryGetValue(h,out before);
                waited=Settle(h,before);
                Acted=DateTime.MinValue;
            }
            View prior;
            bool known=Windows.TryGetValue(h,out prior) && prior.Snapshot!=null;
            var earlierSize=known ? prior.Frame.Size : Size.Empty;
            View view=ForWindow(h);
            bool fullTree;
            var listing=view.Listing(query,inside,limit,a.Flag("full"),out fullTree);
            bool includePicture=screenshot ?? (!known || earlierSize!=view.Frame.Size || fullTree);
            if(known && earlierSize==view.Frame.Size && (fullTree || includePicture))view.RenewSnapshot();
            Last=view;
            var size=view.ImageSize;
            var lines=new List<string> {app.DisplayName+", pid "+app.Pid+(h==Native.GetForegroundWindow() ? ", in front." : ", in the background."),
                "Windows: "+String.Join(" | ",app.Windows.Select((w,i)=>i+" "+(app.Popups.Contains(w) ? Native.Class(w) : Tools.OneLine(Native.Title(w)))+(w==h ? " *" : ""))),
                "Window "+size.Width+"x"+size.Height+" pixels (snapshot "+view.Snapshot+")."};
            if(!view.ExplainedPositions) {
                lines.Add("Positions are element centers in the picture. Use its snapshot ID for coordinate actions.");
                view.ExplainedPositions=true;
            }
            if(waited!=null)lines.Add(waited);
            var result=new Result();
            if(includePicture) {
                try { result.Picture(Native.Capture(h,view.Frame)); } catch(Refused e) { lines.Add("No picture: "+e.Message); }
            }
            lines.AddRange(listing);
            if(view.Limited) lines.Add("The tree reached its traversal limit.");
            if(inside==0) foreach(var popup in app.Windows.Where(w=>w!=h && app.Popups.Contains(w)).Take(4)) {
                StopControl.Check();
                try {
                    Access.Verify(app,"app_state",a,popup,null);
                    var open=ForWindow(popup);
                    var popupListing=open.Listing(query,0,Math.Min(80,limit),a.Flag("full"),out fullTree);
                    if(fullTree)open.RenewSnapshot();
                    lines.Add("Open menu / popup: "+Native.Class(popup)+" (window "+app.Windows.IndexOf(popup)+", snapshot "+open.Snapshot+").");
                    lines.AddRange(popupListing);
                } catch(ElementNotAvailableException) { }
                catch(Refused) {StopControl.Check();}
            }
            return result.Say(String.Join("\n",lines));
        }
    }
}
