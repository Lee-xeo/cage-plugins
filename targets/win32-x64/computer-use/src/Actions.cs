using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Automation;
using System.Windows.Automation.Text;
using Map = System.Collections.Generic.Dictionary<string,object>;
using A = System.Windows.Automation.AutomationElement;

namespace ComputerUse {
    internal static class Actions {
        internal static string Text(Map a,bool empty=false,int max=2000) {
            string s=a.Str("text");
            if(s==null || (!empty && s.Length==0) || s.Length>max || s.IndexOf('\0')>=0)
                throw new Refused("Supply text within the allowed length ("+max+").");
            return s;
        }
        internal static void InWindow(App app,View v,A e) {
            if(!app.Owns(v.Window)) throw new Refused("The target window is no longer available.");
            int provider=e.Current.ProcessId;
            if(provider!=app.Pid && provider!=Native.Pid(v.Window) && Access.Guard.ProcessProtected(provider))
                throw new Refused("The control is protected.");
            int window=e.Current.NativeWindowHandle;
            if(window!=0 && Native.GetAncestor(new IntPtr(window),2)==v.Window) {
                StopControl.Check();
                return;
            }
            A root=A.FromHandle(v.Window);
            var walker=TreeWalker.RawViewWalker;
            for(int depth=0;e!=null && depth<80;depth++,e=walker.GetParent(e))
                if(Automation.Compare(e,root)) {StopControl.Check();return;}
            throw new Refused("The element no longer belongs to the selected window.");
        }
        internal static UiNode Target(View v,Map a,bool allowFocus=false) {
            if(a.ContainsKey("element")) return v.Node(a.Int("element",0,1,Int32.MaxValue));
            if(allowFocus) {
                var focus=v.Focused();
                if(focus!=null) return focus;
            }
            throw new Refused("Specify an element from app_state.");
        }
        internal static System.Windows.Point ScreenPoint(View v,Map a,string prefix) {
            var r=Native.Frame(v.Window);
            if(r.Size!=v.Frame.Size) throw new Refused("The window has changed size. Read it again.");
            var size=v.ImageSize;
            string x=prefix+"x",y=prefix+"y";
            if(!a.ContainsKey(x)||!a.ContainsKey(y)) throw new Refused("Specify both picture coordinates.");
            return new System.Windows.Point(r.Left+a.Number(x,0,0,size.Width-1)*r.Width/size.Width,
                                            r.Top+a.Number(y,0,0,size.Height-1)*r.Height/size.Height);
        }
        internal static UiNode Hit(View v,System.Windows.Point pt) {
            return v.Order.Where(n=>!n.Offscreen && !n.Box.IsEmpty && n.Box.Contains(pt)).OrderByDescending(n=>n.Depth).FirstOrDefault();
        }
        internal static string Click(A e) {
            if(!e.Current.IsEnabled) throw new Refused("The control is disabled.");
            var toggle=View.Pattern<TogglePattern>(e,TogglePattern.Pattern);
            if(toggle!=null) { BackgroundAutomation.Toggle(e); return "Toggle"; }
            var invoke=View.Pattern<InvokePattern>(e,InvokePattern.Pattern);
            if(invoke!=null) { BackgroundAutomation.Invoke(e); return "Invoke"; }
            var item=View.Pattern<SelectionItemPattern>(e,SelectionItemPattern.Pattern);
            if(item!=null) { BackgroundAutomation.Pattern<ISelectionItem>(e,SelectionItemPattern.Pattern).Select(); return "Select"; }
            var exp=View.Pattern<ExpandCollapsePattern>(e,ExpandCollapsePattern.Pattern);
            if(exp!=null && exp.Current.ExpandCollapseState!=ExpandCollapseState.LeafNode) {
                var action=BackgroundAutomation.Pattern<IExpandCollapse>(e,ExpandCollapsePattern.Pattern);
                if(exp.Current.ExpandCollapseState==ExpandCollapseState.Expanded) action.Collapse(); else action.Expand();
                return "ExpandCollapse";
            }
            return null;
        }
        internal static bool TypeValue(A e,string words,bool explicitSelection) {
            if(e.Current.IsPassword) throw new Refused("The password field does not expose editable text.");
            if(!e.Current.IsEnabled) throw new Refused("The text field is disabled.");
            var rich=BackgroundAutomation.RichEdit(e);
            var edit=rich!=IntPtr.Zero ? rich : BackgroundAutomation.BackgroundEdit(e);
            if(edit!=IntPtr.Zero) {
                TypeNative(e,edit,rich!=IntPtr.Zero,words,explicitSelection);
                return true;
            }
            var vp=View.Pattern<ValuePattern>(e,ValuePattern.Pattern);
            if(vp==null || vp.Current.IsReadOnly) return false;
            string held=vp.Current.Value ?? "", before=LineText(held), added=LineText(words);
            int start=before.Length, end=start;
            var tp=View.Pattern<TextPattern>(e,TextPattern.Pattern);
            if(tp!=null && tp.SupportedTextSelection!=SupportedTextSelection.None) {
                var ranges=tp.GetSelection();
                if(ranges.Length==1) {
                    var pre=tp.DocumentRange.Clone();
                    pre.MoveEndpointByRange(TextPatternRangeEndpoint.End,ranges[0],TextPatternRangeEndpoint.Start);
                    string prefix=LineText(pre.GetText(-1)), selected=LineText(ranges[0].GetText(-1));
                    if(before.StartsWith(prefix+selected,StringComparison.Ordinal) && (explicitSelection || e.Current.HasKeyboardFocus || selected.Length>0)) {
                        start=prefix.Length; end=start+selected.Length;
                    }
                }
            }
            string wanted=held.Substring(0,RawOffset(held,start))+words+held.Substring(RawOffset(held,end));
            if(vp.Current.Value!=held) throw new Refused("The field changed before typing. Read it again.");
            StopControl.Check();
            BackgroundAutomation.Pattern<IValue>(e,ValuePattern.Pattern).SetValue(wanted);
            string actual=ReadTypedValue(vp,LineText(wanted));
            VerifyTyping(before,added,start,end,LineText(actual));
            int next=start+added.Length;
            if(tp!=null && (explicitSelection || e.Current.HasKeyboardFocus) && tp.SupportedTextSelection!=SupportedTextSelection.None) {
                try {
                    var caret=BackgroundAutomation.Pattern<IText>(e,TextPattern.Pattern).GetDocumentRange();
                    caret.MoveEndpointByRange(TextPatternRangeEndpoint.End,caret,TextPatternRangeEndpoint.Start);
                    caret.Move(TextUnit.Character,new StringInfo(actual.Substring(0,RawOffset(actual,next))).LengthInTextElements);
                    caret.Select();
                } catch(COMException) {
                    throw new Refused("The text was inserted at character "+start+", but the editor did not move the caret to character "+next+". Read the field before continuing.");
                } catch(InvalidOperationException) {
                    throw new Refused("The text was inserted at character "+start+", but the editor did not confirm the new caret. Read the field before continuing.");
                }
            }
            return true;
        }
        static string ReadTypedValue(ValuePattern value,string expected) {
            // Web accessibility providers can acknowledge SetValue before the
            // renderer publishes the new value. Verify without issuing a second write.
            string actual=value.Current.Value ?? "";
            for(int i=0;i<20 && LineText(actual)!=expected;i++) {
                StopControl.Wait(30);
                actual=value.Current.Value ?? "";
            }
            return actual;
        }
        static void TypeNative(A e,IntPtr edit,bool rich,string words,bool explicitSelection) {
            if(BackgroundAutomation.EditReadOnly(edit)) throw new Refused("The editor is read-only.");
            string held=BackgroundAutomation.EditText(edit), before=LineText(held), added=LineText(words);
            int first,last;
            BackgroundAutomation.Selection(edit,out first,out last);
            // Rich Edit exposes CRLF through WM_GETTEXT but internally counts each
            // paragraph break as one UTF-16 code unit. Standard Edit counts both.
            string native=rich ? before : held;
            if(first<0 || last<first || last>native.Length) throw new Refused("The editor selection changed. Read the field again.");
            bool useSelection=explicitSelection || last>first || e.Current.HasKeyboardFocus || (rich && first>0);
            int start=useSelection ? LogicalOffset(native,first) : before.Length;
            int end=useSelection ? LogicalOffset(native,last) : start;
            if(BackgroundAutomation.EditText(edit)!=held) throw new Refused("The editor changed before typing. Read it again.");
            if(!useSelection && first!=native.Length) BackgroundAutomation.Select(edit,native.Length,native.Length);
            StopControl.Check();
            BackgroundAutomation.ReplaceSelection(edit,added.Replace("\n",rich ? "\r" : "\r\n"),start);
            string actual;
            try { actual=BackgroundAutomation.EditText(edit); }
            catch(Refused) {
                throw new Refused("The edit was sent at character "+start+" (zero-based UTF-16 offset), but its result could not be read. Read the field before retrying.");
            }
            VerifyTyping(before,added,start,end,LineText(actual));
        }
        static string LineText(string text) { return (text ?? "").Replace("\r\n","\n").Replace('\r','\n'); }

        static int LogicalOffset(string text,int raw) {
            int count=raw;
            for(int i=0;i+1<raw;i++) if(text[i]=='\r' && text[i+1]=='\n') count--;
            return count;
        }
        static int RawOffset(string text,int logical) {
            int i=0;
            for(;logical>0 && i<text.Length;i++,logical--)
                if(text[i]=='\r' && i+1<text.Length && text[i+1]=='\n') i++;
            return i;
        }
        static int CommonPrefix(string a,string b) {
            int n=0, limit=Math.Min(a.Length,b.Length);
            while(n<limit && a[n]==b[n])n++;
            return n;
        }
        static void VerifyTyping(string before,string words,int start,int end,string actual) {
            string baseText=before.Remove(start,end-start);
            string expected=baseText.Insert(start,words);
            if(actual==expected)return;
            if(actual==before)
                throw new Refused("The editor did not insert the text at expected character "+start+" (zero-based UTF-16 offset).");
            if(actual.Length==expected.Length && words.Length>0) {
                int upper=CommonPrefix(baseText,actual), lower=baseText.Length;
                while(lower>0 && baseText[lower-1]==actual[lower+words.Length-1])lower--;
                if(lower<=upper) {
                    int found=actual.IndexOf(words,lower,StringComparison.Ordinal);
                    if(found>=0 && found<=upper && (found==upper || actual.IndexOf(words,found+1,upper-found+words.Length-1,StringComparison.Ordinal)<0))
                        throw new Refused("The editor inserted the text at character "+found+" instead of expected character "+start+" (zero-based UTF-16 offsets). Read the field before retrying.");
                }
            }
            throw new Refused("The editor changed the text, but the insertion position could not be verified. Expected character "+start+
                " (zero-based UTF-16 offset). First difference from the expected result is at character "+CommonPrefix(expected,actual)+". Read the field before retrying.");
        }
        internal static void SelectText(A e,Map a) {
            if(e.Current.IsPassword) throw new Refused("Text selection is unavailable in this field.");
            var tp=View.Pattern<TextPattern>(e,TextPattern.Pattern);
            if(tp==null || tp.SupportedTextSelection==SupportedTextSelection.None) throw new Refused("The control does not offer text selection.");
            string word=Text(a,true), where=a.Str("where","select");
            if(where!="select" && where!="before" && where!="after") throw new Refused("where must be select, before or after.");
            int occurrence=a.Int("occurrence",1,1,100000);
            var rich=BackgroundAutomation.RichEdit(e);
            var edit=rich!=IntPtr.Zero ? rich : BackgroundAutomation.BackgroundEdit(e);
            if(edit!=IntPtr.Zero) {
                string document=BackgroundAutomation.EditText(edit);
                if(rich!=IntPtr.Zero) {document=LineText(document);word=LineText(word);}
                else if(document.IndexOf("\r\n",StringComparison.Ordinal)>=0) word=LineText(word).Replace("\n","\r\n"); // classic Edit and WinForms boxes keep CRLF
                int start=0, end=where=="after" ? document.Length : 0;
                if(word.Length>0) {
                    int offset=0;
                    for(int i=0;i<occurrence;i++) {
                        start=document.IndexOf(word,offset,StringComparison.Ordinal);
                        if(start<0) throw new Refused("The requested occurrence was not found.");
                        offset=start+word.Length;
                    }
                    end=offset;
                    if(where=="after") start=end;
                    else if(where=="before") end=start;
                } else start=end;
                BackgroundAutomation.Select(edit,start,end);
                return;
            }
            var search=BackgroundAutomation.Pattern<IText>(e,TextPattern.Pattern).GetDocumentRange();
            var match=search;
            if(word.Length>0) {
                for(int i=0;i<occurrence;i++) {
                    match=search.FindText(word,0,0);
                    if(match==null) throw new Refused("The requested occurrence was not found.");
                    search.MoveEndpointByRange(TextPatternRangeEndpoint.Start,match,TextPatternRangeEndpoint.End);
                }
            }
            if(where=="after") match.MoveEndpointByRange(TextPatternRangeEndpoint.Start,match,TextPatternRangeEndpoint.End);
            else if(where=="before" || word.Length==0) match.MoveEndpointByRange(TextPatternRangeEndpoint.End,match,TextPatternRangeEndpoint.Start);
            match.Select();
        }
        static T Need<T>(A e,AutomationPattern p) where T:class {
            return View.Pattern<T>(e,p) ?? Fail<T>("The control does not support "+p.ProgrammaticName+".");
        }
        static T Fail<T>(string s) { throw new Refused(s); }
        internal static void Set(View v,A e,Map a) {
            string attr=a.Str("attribute","value");
            object value=a.Get("value");
            if(value==null) throw new Refused("A value is required.");
            bool flag=value is bool && (bool)value;
            if(new[]{"selected","focused","expanded","minimized"}.Contains(attr) && !(value is bool))
                throw new Refused("This attribute takes true or false.");
            switch(attr) {
            case "selected":
                var selection=Need<SelectionItemPattern>(e,SelectionItemPattern.Pattern);
                var item=BackgroundAutomation.Pattern<ISelectionItem>(e,SelectionItemPattern.Pattern);
                if(flag) item.Select(); else if(selection.Current.IsSelected) item.RemoveFromSelection();
                break;
            case "focused":
                if(!flag || Native.GetForegroundWindow()!=v.Window) throw new Refused("Place the target window in front to set keyboard focus.");
                e.SetFocus(); break;
            case "expanded":
                var expand=BackgroundAutomation.Pattern<IExpandCollapse>(e,ExpandCollapsePattern.Pattern);
                if(flag) expand.Expand(); else expand.Collapse(); break;
            case "minimized":
                Need<WindowPattern>(e,WindowPattern.Pattern).SetWindowVisualState(flag ? WindowVisualState.Minimized : WindowVisualState.Normal);break;
            case "position": case "size":
                string[] parts=(value as string ?? "").Split(',');
                double x,y;
                if(parts.Length!=2 || !Double.TryParse(parts[0],NumberStyles.Float,CultureInfo.InvariantCulture,out x) ||
                    !Double.TryParse(parts[1],NumberStyles.Float,CultureInfo.InvariantCulture,out y) ||
                    Double.IsInfinity(x)||Double.IsInfinity(y)||Double.IsNaN(x)||Double.IsNaN(y)) throw new Refused("Give a pair of pixel coordinates.");
                var transform=Need<TransformPattern>(e,TransformPattern.Pattern);
                if(attr=="position") transform.Move(x,y); else transform.Resize(x,y); break;
            case "value":
                if(value is bool) {
                    var toggle=Need<TogglePattern>(e,TogglePattern.Pattern);
                    for(int i=0;i<2 && toggle.Current.ToggleState!=(flag ? ToggleState.On : ToggleState.Off);i++) BackgroundAutomation.Toggle(e);
                    if(toggle.Current.ToggleState!=(flag ? ToggleState.On : ToggleState.Off)) throw new Refused("The control did not take the requested toggle state.");
                } else {
                    var range=View.Pattern<RangeValuePattern>(e,RangeValuePattern.Pattern);
                    double d;
                    if(range!=null && Double.TryParse(Convert.ToString(value,CultureInfo.InvariantCulture),NumberStyles.Float,CultureInfo.InvariantCulture,out d)) {
                        if(range.Current.IsReadOnly || d<range.Current.Minimum || d>range.Current.Maximum || Double.IsNaN(d)) throw new Refused("The range value is unavailable.");
                        BackgroundAutomation.Pattern<IRangeValue>(e,RangeValuePattern.Pattern).SetValue(d);
                    } else {
                        string s=value as string;
                        if(s==null || s.Length>2000 || s.IndexOf('\0')>=0) throw new Refused("Supply a text value of up to 2000 characters.");
                        var vp=Need<ValuePattern>(e,ValuePattern.Pattern);
                        if(vp.Current.IsReadOnly) throw new Refused("The field is read-only.");
                        BackgroundAutomation.Pattern<IValue>(e,ValuePattern.Pattern).SetValue(s);
                    }
                }
                break;
            default: throw new Refused("Unknown value attribute.");
            }
        }
        internal static bool Scroll(View v,UiNode n,Map a) {
            string direction=a.Str("direction","down");
            if(!new[]{"up","down","left","right"}.Contains(direction)) throw new Refused("Unknown scroll direction.");
            bool vertical=direction=="up"||direction=="down";
            double pages=a.Number("pages",1,0.1,20)*(direction=="up"||direction=="left" ? -1 : 1);
            IEnumerable<UiNode> candidates;
            if(n==null) candidates=v.Order.Where(row=>!row.Offscreen).OrderByDescending(row=>row.Box.IsEmpty ? 0 : row.Box.Width*row.Box.Height);
            else {
                var chain=new List<UiNode>();
                while(n!=null) {chain.Add(n);v.Nodes.TryGetValue(n.Parent,out n);}
                candidates=chain;
            }
            foreach(var cand in candidates) {
                var sc=View.Pattern<ScrollPattern>(cand.Element,ScrollPattern.Pattern);
                if(sc==null) continue;
                var p=sc.Current;
                if(vertical ? !p.VerticallyScrollable : !p.HorizontallyScrollable) continue;
                double size=vertical ? p.VerticalViewSize : p.HorizontalViewSize;
                double old=vertical ? p.VerticalScrollPercent : p.HorizontalScrollPercent;
                double next=Math.Max(0,Math.Min(100,old+100*pages*size/Math.Max(0.001,100-size)));
                BackgroundAutomation.Pattern<IScroll>(cand.Element,ScrollPattern.Pattern).SetScrollPercent(vertical ? ScrollPattern.NoScroll : next,vertical ? next : ScrollPattern.NoScroll);
                return true;
            }
            return false;
        }
        internal static string Action(A e,string which) {
            var choices=new Dictionary<string,Action>(StringComparer.OrdinalIgnoreCase);
            var ip=View.Pattern<InvokePattern>(e,InvokePattern.Pattern);
            if(ip!=null) choices.Add("Invoke",()=>BackgroundAutomation.Invoke(e));
            var tp=View.Pattern<TogglePattern>(e,TogglePattern.Pattern);
            if(tp!=null) choices.Add("Toggle",()=>BackgroundAutomation.Toggle(e));
            var sp=View.Pattern<SelectionItemPattern>(e,SelectionItemPattern.Pattern);
            if(sp!=null) {choices.Add("Select",()=>BackgroundAutomation.Pattern<ISelectionItem>(e,SelectionItemPattern.Pattern).Select());
                choices.Add("AddToSelection",()=>BackgroundAutomation.Pattern<ISelectionItem>(e,SelectionItemPattern.Pattern).AddToSelection());
                choices.Add("RemoveFromSelection",()=>BackgroundAutomation.Pattern<ISelectionItem>(e,SelectionItemPattern.Pattern).RemoveFromSelection());}
            var ep=View.Pattern<ExpandCollapsePattern>(e,ExpandCollapsePattern.Pattern);
            if(ep!=null && ep.Current.ExpandCollapseState!=ExpandCollapseState.LeafNode) {choices.Add("Expand",()=>BackgroundAutomation.Pattern<IExpandCollapse>(e,ExpandCollapsePattern.Pattern).Expand());
                choices.Add("Collapse",()=>BackgroundAutomation.Pattern<IExpandCollapse>(e,ExpandCollapsePattern.Pattern).Collapse());}
            var si=View.Pattern<ScrollItemPattern>(e,ScrollItemPattern.Pattern);
            if(si!=null) choices.Add("ScrollIntoView",()=>BackgroundAutomation.Pattern<IScrollItem>(e,ScrollItemPattern.Pattern).ScrollIntoView());
            var rp=View.Pattern<RangeValuePattern>(e,RangeValuePattern.Pattern);
            if(rp!=null && !rp.Current.IsReadOnly) {
                choices.Add("Increment",()=>BackgroundAutomation.Pattern<IRangeValue>(e,RangeValuePattern.Pattern).SetValue(Math.Min(rp.Current.Maximum,rp.Current.Value+rp.Current.SmallChange)));
                choices.Add("Decrement",()=>BackgroundAutomation.Pattern<IRangeValue>(e,RangeValuePattern.Pattern).SetValue(Math.Max(rp.Current.Minimum,rp.Current.Value-rp.Current.SmallChange)));
            }
            if(which==null) return choices.Count==0 ? "(no parameter-free pattern actions)" : String.Join(", ",choices.Keys);
            Action perform;
            if(!choices.TryGetValue(which,out perform)) throw new Refused("The element does not offer that action.");
            perform(); return "Performed "+which+".";
        }
        static string MenuName(string s) { return s.Replace("&","").Trim().TrimEnd('.','…').TrimEnd(); }
        internal static T FindMenuItem<T>(List<T> items,Func<T,string> label,string title) {
            string name=MenuName(title);
            var matches=items.Where(e=>String.Equals(MenuName(label(e)),name,StringComparison.OrdinalIgnoreCase)).ToList();
            if(matches.Count==0)matches=items.Where(e=>MenuName(label(e)).StartsWith(name,StringComparison.OrdinalIgnoreCase)).ToList();
            if(matches.Count!=1)throw new Refused("The menu title is missing or ambiguous.");
            return matches[0];
        }
        static List<A> MenuItems(A parent) {
            var result=new List<A>();
            foreach(A child in parent.FindAll(TreeScope.Children,Condition.TrueCondition)) {
                if(child.Current.ControlType==ControlType.MenuItem) result.Add(child);
                else if(child.Current.ControlType==ControlType.Menu) result.AddRange(MenuItems(child));
            }
            return result;
        }
        static List<A> PopupItems(View view,HashSet<IntPtr> before) {
            int pid=Native.Pid(view.Window);
            foreach(IntPtr h in Native.Handles(IntPtr.Zero)) {
                if(h==view.Window || !Native.IsWindowVisible(h) || Native.Pid(h)!=pid) continue;
                if(Native.GetAncestor(h,3)!=Native.GetAncestor(view.Window,3) && before.Contains(h)) continue;
                A popup=A.FromHandle(h);
                var items=MenuItems(popup);
                if(items.Count>0) return items;
            }
            return new List<A>();
        }
        internal static string Menu(View view,Map args) {
            object[] path=args.Items("path");
            if(path.Length>8 || path.Any(p=>!(p is string)||String.IsNullOrWhiteSpace((string)p)))
                throw new Refused("path must contain up to eight menu titles.");
            string classic=ClassicMenus.ReadOrChoose(view.Window,path);
            if(classic!=null)return classic;
            var bars=view.Order.Where(n=>n.Role=="MenuBar" && n.Id!="SystemMenuBar").Select(n=>n.Element);
            var items=bars.SelectMany(MenuItems).ToList();
            for(int i=0;i<path.Length;i++) {
                var current=FindMenuItem(items,e=>e.Current.Name,(string)path[i]);
                string title=MenuName(current.Current.Name);
                var children=MenuItems(current);
                if(children.Count>0) {items=children;continue;}
                var xp=View.Pattern<ExpandCollapsePattern>(current,ExpandCollapsePattern.Pattern);
                bool expandable=xp!=null && xp.Current.ExpandCollapseState!=ExpandCollapseState.LeafNode;
                var before=new HashSet<IntPtr>(Native.Handles(IntPtr.Zero));
                if(expandable) { if(xp.Current.ExpandCollapseState!=ExpandCollapseState.Expanded) BackgroundAutomation.Pattern<IExpandCollapse>(current,ExpandCollapsePattern.Pattern).Expand(); }
                else BackgroundAutomation.Invoke(current);
                if(i==0 || i+1<path.Length || expandable) {
                    for(int j=0;j<10;j++) {
                        Thread.Sleep(40);
                        try {children=MenuItems(current);} catch(ElementNotAvailableException) { }
                        if(children.Count==0) children=PopupItems(view,before);
                        if(children.Count>0) break;
                    }
                }
                if(children.Count!=0) items=children;
                else if(i==path.Length-1) return "Chose "+title+".";
                else throw new Refused("That item has no exposed submenu.");
            }
            return items.Count==0 ? "(no menu items exposed)" : String.Join("\n",items.Select(e=>e.Current.Name+
                (String.IsNullOrEmpty(e.Current.AcceleratorKey) ? "" : " ("+e.Current.AcceleratorKey+")")));
        }
    }
}
