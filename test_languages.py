import json
from unittest.mock import patch
import i18n
from stats import App
from test_store import Case,message
from register import shortcuts,change


class Languages(Case):
    def setUp(self):
        super().setUp()
        self.s.put("bot_id",78123)
        self.s.put("owner",1)
        self.app=App(self.s,1)

    def draw(self,fn,*args):
        fn(*args)
        row=self.s.claim()
        body=json.loads(row["body"])
        self.s.atomic(self.s.receipt,row,{"message_id":111})
        return body

    def test_ui_not_model_language(self):
        i18n.validate()
        self.assertEqual(i18n.current(self.s),"en")
        self.assertIn("Main menu",self.draw(self.app.home)["text"])
        self.assertIn("Open /new",self.draw(self.app.guide,0)["text"])
        self.assertIn("Unknown command",self.draw(self.app.open_ui,"unknown")["text"])
        self.assertIn("General settings",self.draw(self.app.open_ui,"general")["text"])
        with patch("drivers.CodexAdapter.installed",return_value="fixture"):
            self.assertIn("New conversation",self.draw(self.app.open_ui,"new")["text"])
        self.assertEqual([x["command"] for x in shortcuts("ru")],[x["command"] for x in shortcuts("en")])
        self.assertIn("Общие настройки",self.draw(self.app.action,"language","ru")["text"])
        self.s.atomic(self.s.recover,1)
        self.assertIn("главное меню", self.draw(self.app.home)["text"])
        m=message(32,"/new")
        m["message"]["from"]["language_code"]="en"
        self.s.accept(1,[m])
        self.assertEqual(i18n.current(self.s),"ru")
        self.assertIn("General settings",self.draw(self.app.action,"language","auto")["text"])
        m=message(33,"/new")
        m["message"]["from"]["language_code"]="ru-RU"
        self.s.accept(1,[m])
        self.assertEqual(i18n.current(self.s),"ru")
        self.s.accept(1,[message(34,"text",owner=2)])
        self.assertEqual(i18n.current(self.s),"ru")
        self.s.accept(1,[message(35,"text")])
        self.assertEqual(i18n.current(self.s),"en")

    def test_agent_text_unchanged(self):
        from catalog import register,ROOT
        register(self.s,("sid","codex",str(ROOT),"model","Проект",1000))
        self.s.put("voice","text")
        self.s.sql("insert into jobs values('j',10,1,'sid','codex','done',?,null,10,null)",json.dumps(dict(text="hello")))
        body=self.draw(self.app.deliver,self.app.job("j"),"Общие настройки\nНовый диалог",{},True)
        self.assertIn("Общие настройки",body["text"])

    def test_reversible_mcp(self):
        for name in ("config.toml","opencode.json"):
            p=self.folder/name
            change(p,True)
            self.assertIn("harness-bridge",p.read_text())
            change(p,False)
            self.assertFalse(p.exists())
            p.write_text("{}" if name.endswith("json") else "# Custom file\n",encoding="utf-8")
            before=p.read_bytes()
            backup=change(p,True)
            self.assertEqual(backup.read_bytes(),before)
            change(p,False)
            self.assertEqual(p.read_bytes(),before)
        p=self.folder/"other.toml"
        p.write_text('[mcp_servers.harness-bridge]\ncommand="other"\n')
        before=p.read_bytes()
        with self.assertRaises(RuntimeError):change(p,True)
        self.assertEqual(before,p.read_bytes())
