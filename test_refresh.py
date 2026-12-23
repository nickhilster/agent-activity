import time
import tkinter as tk
from agent_activity import App

root=tk.Tk()
root.withdraw()
app=App(root)
# Cancel scheduled refresh; exercise rendering without local session changes.
for job in root.tk.call("after","info"):
    root.after_cancel(job)
now=time.time()
item=dict(key="synthetic-1",agent="Luna",title="Synthetic test",status="Working",activity="Running tests",stamp=now,evidence="Test lifecycle")
data=dict(host="test",time="2026-12-23T13:05:00",sessions=[item],coverage=[],services=[],processes=[])
try:
    app.paint_simple(data)
    root.update_idletasks()
    first=tuple(app.cards.winfo_children())
    app.paint_simple(data)
    root.update_idletasks()
    assert tuple(app.cards.winfo_children())==first, "Refreshing unchanged data replaced visible widgets"
    app.paint_simple(dict(data,sessions=[dict(item,activity="Writing report")]))
    root.update_idletasks()
    assert tuple(app.cards.winfo_children())==first, "Updating activity replaced visible widgets"
    second=dict(item,key="synthetic-2",title="A second session")
    app.paint_simple(dict(data,sessions=[item,second]))
    original=app.card_widgets[item["key"]][0]
    app.paint_simple(dict(data,sessions=[second,item]))
    assert app.cards.pack_slaves()[1]==original, "Reordered cards did not preserve identity"
    app.paint_simple(dict(data,sessions=[dict(item,status="Waiting")]))
    assert app.card_widgets[item["key"]][0]==original, "Status change replaced the session"
    assert second["key"] not in app.card_widgets
    from tkinter import font
    body=app.card_widgets[item["key"]][4]
    before=font.Font(font=body.cget("font")).actual("size")
    app.set_size("L")
    after=font.Font(font=body.cget("font")).actual("size")
    assert after>before, "Large must enlarge existing text"
    assert app.card_widgets[item["key"]][0]==original, "Resizing replaced a card"
    assert int(app.style.lookup("Treeview","rowheight"))>32, "Large must grow technical rows"
    app.set_size("S")
    assert font.Font(font=body.cget("font")).actual("size")<after
    app.set_size("M")
    app.paint(dict(data,coverage=["Codex: 1h 30m ago","Muse: no session index"]))
    assert "1h 30m ago" in app.provider_status.cget("text")
    assert "no session index" in app.provider_status.cget("text")
    # Technical rows should also be kept alive and preserve selection.
    app.fill(app.services,[("u",("Luna","task","Running",1,"1m","1 MB","1s"),"active")])
    app.services.selection_set("u")
    deleted=[]
    delete=app.services.delete
    def track(*args):
        deleted.extend(args)
        return delete(*args)
    app.services.delete=track
    app.fill(app.services,[("u",("Luna","task","Running",1,"2m","1 MB","2s"),"active")])
    assert not deleted, "Technical refresh deleted an unchanged row identity"
    assert app.services.selection()==("u",)
    print("PASS: unchanged and changed refresh preserve card identity; technical rows update in place")
finally:
    app.close()
