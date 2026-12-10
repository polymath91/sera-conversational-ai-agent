import re,html
from PySide6.QtCore import Qt,QSize
from PySide6.QtGui import QTextDocument,QAbstractTextDocumentLayout,QPalette
from PySide6.QtWidgets import QTextBrowser,QSizePolicy

MAX_RENDER_CHARS=120000

def safe_markdown(text):
    # Disable raw HTML, automatic links and remote image fetching.
    from markdown_it import MarkdownIt
    source=str(text or '')[:MAX_RENDER_CHARS]
    parser=MarkdownIt('commonmark',dict(html=False,linkify=False,typographer=False)).enable('table')
    def image_rule(tokens,idx,options,env):
        return html.escape('[Image: '+str(tokens[idx].content or 'attachment')+']')
    def link_open(tokens,idx,options,env): return '<span>'
    def link_close(tokens,idx,options,env): return '</span>'
    parser.renderer.rules['image']=image_rule
    parser.renderer.rules['link_open']=link_open
    parser.renderer.rules['link_close']=link_close
    return parser.render(source)

class SafeMessageDocument(QTextDocument):
    def loadResource(self,kind,name):
        # Chat content cannot silently retrieve external or local resources.
        return None

class MarkdownMessage(QTextBrowser):
    def __init__(self,text='',role='cera',parent=None):
        super().__init__(parent)
        self._raw=''
        self._role=role
        self.setProperty('role',role)
        self.setObjectName('chatMessage')
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.setReadOnly(True)
        self.setFrameShape(QTextBrowser.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Expanding,QSizePolicy.Fixed)
        self.setMinimumWidth(100)
        self.setDocument(SafeMessageDocument(self))
        self.document().setDocumentMargin(12)
        self.document().documentLayout().documentSizeChanged.connect(self._fit)
        self.setText(text)

    def text(self): return self._raw

    def setText(self,text):
        self._raw=str(text or '')
        position=self.textCursor().position()
        foreground=self.palette().color(QPalette.Text).name()
        if self._role=='user':
            body='<p>'+html.escape(self._raw[:MAX_RENDER_CHARS]).replace(chr(10),'<br>')+'</p>'
        else:
            try: body=safe_markdown(self._raw)
            except Exception: body='<p>'+html.escape(self._raw[:MAX_RENDER_CHARS]).replace(chr(10),'<br>')+'</p>'
        css='body {font-family: Segoe UI; font-size: 11pt; color: '+foreground+';} p {margin-top: 3px; margin-bottom: 10px;} h1,h2,h3 {margin-top: 14px; margin-bottom: 8px;} pre {background-color:#20242c;color:#e6ebf5;font-family:Consolas;white-space:pre-wrap;padding:12px;} code {font-family:Consolas;} table {border-collapse:collapse;} td,th {border:1px solid #59616e;padding:6px;} blockquote {color:#8491a6;margin-left:14px;}'
        self.document().setDefaultStyleSheet(css)
        self.setHtml(body)
        cursor=self.textCursor()
        cursor.setPosition(min(position,max(0,self.document().characterCount()-1)))
        self.setTextCursor(cursor)
        self._fit()

    def _fit(self,*args):
        height=max(48,int(self.document().size().height()+4))
        if self.minimumHeight()!=height or self.maximumHeight()!=height: self.setFixedHeight(height)

    def resizeEvent(self,event):
        super().resizeEvent(event)
        self.document().setTextWidth(max(80,self.viewport().width()))
        self._fit()
