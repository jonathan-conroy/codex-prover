"""Read LaTeX labels without executing TeX or guessing destination names."""
import re


def group(text, pos):
    if pos >= len(text) or text[pos] != '{':
        raise ValueError('Expected TeX group')
    start=pos+1;depth=1;pos+=1
    while pos < len(text):
        if text[pos]=='\\':
            pos+=2;continue
        if text[pos]=='{':depth+=1
        elif text[pos]=='}':
            depth-=1
            if depth==0:return text[start:pos],pos+1
        pos+=1
    raise ValueError('Unclosed TeX group')


def references(aux):
    result={}
    for match in re.finditer(r'\\newlabel\s*(?=\{)',aux):
        try:
            label,pos=group(aux,match.end())
            fields,_=group(aux,pos)
            values=[];pos=0
            while pos<len(fields) and fields[pos]=='{':
                value,pos=group(fields,pos);values.append(value)
            if len(values)>=2:
                result[label]={'number':values[0],'page':values[1],
                               'destination':values[3] if len(values)>3 else ''}
        except ValueError:
            continue
    return result
