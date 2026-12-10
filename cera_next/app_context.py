import re

BROWSER_PATTERN=re.compile(r'(?<![\w])(?:google chrome|chrome|opera gx|opera|microsoft edge|edge)(?![\w])',re.IGNORECASE)
ACTION_PATTERN=re.compile(r'\b(?:open|launch|switch|use|play|search|browse|navigate|tab|click|scroll|forward|back|close|focus)\b|తెరువు|చెయ్యి|చేయి|వెళ్ళు|ఓపెన్',re.IGNORECASE)
NEGATION_PATTERN=re.compile(r'\b(?:not|never|avoid|instead of|don.t|do not)\b|కాదు|వద్దు',re.IGNORECASE)
BROWSER_TOOLS=frozenset({'open_url','web_search','youtube_search','youtube_play_first','youtube_play_verified','browser_tabs','browser_switch_tab','browser_back','browser_forward','browser_read_page','browser_click_text','browser_scroll','media_seek_forward','media_control'})

def canonical_browser(value):
    from .browsing import normalize_browser
    return normalize_browser(str(value or '')) or ''

class ApplicationContext:
    def __init__(self):
        self.browser=''
        self.explicit=''
        self.ambiguous=False

    def observe_user(self,text):
        text=str(text or '')
        self.explicit=''
        self.ambiguous=False
        matches={canonical_browser(m.group()) for m in BROWSER_PATTERN.finditer(text)}-{''}
        if not matches or not ACTION_PATTERN.search(text): return
        if len(matches)!=1 or NEGATION_PATTERN.search(text):
            self.ambiguous=True
            return
        self.explicit=next(iter(matches))

    def route(self,name,args):
        args=dict(args)
        if name=='launch_app':
            requested=canonical_browser(args.get('name'))
            if requested and self.explicit and requested!=self.explicit: raise ValueError('Requested browser conflicts with explicit user target')
            if requested and self.ambiguous: raise ValueError('Browser target needs clarification')
            return args
        if name not in BROWSER_TOOLS: return args
        if self.ambiguous: raise ValueError('Browser target needs clarification')
        supplied=str(args.get('browser') or '').strip()
        requested=canonical_browser(supplied)
        if supplied and not requested: raise ValueError('Unsupported browser target')
        if self.explicit and requested and requested!=self.explicit: raise ValueError('Tool browser conflicts with explicit user target')
        target=self.explicit or requested or self.browser
        if target: args['browser']=target
        return args

    def accept_result(self,result):
        if not isinstance(result,dict) or not result.get('ok') or not result.get('verified'): return
        key=canonical_browser(result.get('browser'))
        if key: self.browser=key

    def reset(self):
        self.browser=self.explicit=''
        self.ambiguous=False
