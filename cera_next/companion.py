from dataclasses import dataclass
import re,time,threading
@dataclass(frozen=True)
class CompanionContext:
    situation: str='casual'
    mood_hint: str='unknown'
    tone: str='warm and natural'
    initiative: bool=False
    humor: bool=False
    def instruction(self):
        return ('Companion response guidance: situation='+self.situation+'; tentative mood cue='+self.mood_hint+'; tone='+self.tone+'. These are provisional conversational cues, not psychological diagnoses. '+('Offer one relevant optional next step or follow-up when useful. ' if self.initiative else 'Do not force a follow-up question. ')+('Light contextual humor is welcome.' if self.humor else 'Avoid teasing or forced humor.'))
def assess(text):
    text=str(text or str()).casefold()
    def matches(pattern):
        return bool(re.search(pattern,text))
    serious=matches(r'\b(grief|died|panic|unsafe|emergency|suicidal|suicide|self.harm|abuse|terrified|hopeless)\b')
    work=matches(r'\b(code|coding|debug|error|project|deadline|build|deploy|python|flutter|meeting|exam|work)\b')
    sad=matches(r'\b(sad|lonely|upset|crying|heartbroken|overwhelmed|exhausted|tired|disappointed)\b')
    frustrated=matches(r'\b(frustrated|annoyed|angry|stuck|not working|failed again)\b')
    positive=matches(r'\b(happy|excited|amazing|awesome|finally|success|celebrate|proud)\b')
    direct=matches(r'\b(only|just answer|no questions|stop asking|no jokes)\b')
    if serious:
        return CompanionContext('serious','possible distress','calm, grounded and supportive',False,False)
    mood='possible frustration' if frustrated else ('possible low mood' if sad else ('positive cue' if positive else 'unknown'))
    tone='patient, practical and reassuring' if frustrated or sad else ('encouraging and energetic' if positive else ('focused and efficient' if work else 'warm and natural'))
    return CompanionContext('work' if work else 'casual',mood,tone,not direct and (work or positive or sad or frustrated),not direct and not work and not sad and not frustrated)
class CompanionState:
    def __init__(self,clock=time.monotonic):
        self.clock=clock
        self.lock=threading.RLock()
        self.current=CompanionContext()
        self.updated=0.0
        self.last_initiative=None
    def observe(self,text):
        context=assess(text)
        with self.lock:
            now=self.clock()
            if context.initiative and self.last_initiative is not None and now-self.last_initiative<45:
                from dataclasses import replace
                context=replace(context,initiative=False)
            if context.initiative:
                self.last_initiative=now
            self.current=context
            self.updated=now
            return context
    def snapshot(self):
        with self.lock:
            return self.current if self.clock()-self.updated<=180 else CompanionContext()
