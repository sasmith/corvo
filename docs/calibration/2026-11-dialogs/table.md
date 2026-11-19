| id | model | type | gp | Alex S/L | judge S/L | judge flags | reviewer dialog err/minor | gp lines/total | pick |
|---|---|---|---|---|---|---|---|---|---|
| s01 | claude-opus-5-5 | service / shop | es.a1.direct_object_pronouns | 4/5 | 4/4 | 3 | 2/1 | 4/10 |  |
| s02.A | gemini-4-argon | doctor | es.a1.tener_que | 3/3 | 4/3 | 3 | 3/2 | 6/10 |  |
| s02.B | claude-opus-5-5 | doctor | es.a1.tener_que | 5/4 | 4/4 | 3 | 2/1 | 4/10 | * |
| s02.C | kimi-k3.1-pro | doctor | es.a1.tener_que | 4/4 | 4/3 | 4 | 4/2 | 3/10 |  |
| s02.D | claude-opus-5 | doctor | es.a1.tener_que | 4/4 | 4/3 | 3 | 2/1 | 4/10 |  |
| s03.A | claude-opus-5 | rental / housing | es.a1.irregular_yo | 3/- | 4/3 | 3 | 4/2 | 4/10 |  |
| s03.B | gemini-4-argon | rental / housing | es.a1.irregular_yo | 2/3 | 2/2 | 6 | 6/1 | 5/8 |  |
| s03.C | kimi-k3.1-pro | rental / housing | es.a1.irregular_yo | 5/5 | 4/4 | 3 | 2/2 | 4/10 | * |
| s03.D | claude-opus-5-5 | rental / housing | es.a1.irregular_yo | 4/4 | 4/4 | 3 | 2/2 | 5/10 |  |
| s04.D | kimi-k3.1-pro | directions | es.a1.tener_que | 4/3 | 4/3 | 4 | 3/2 | 7/9 |  |
| s04.C | claude-opus-5 | directions | es.a1.tener_que | 4/- | 3/3 | 5 | 2/1 | 6/10 | * |
| s04.B | gemini-4-argon | directions | es.a1.tener_que | 3/- | 3/3 | 5 | 3/1 | 6/9 |  |
| s04.A | claude-opus-5-5 | directions | es.a1.tener_que | 4/4 | 4/4 | 2 | 1/0 | 5/10 |  |
| s05 | claude-opus-5-5 | restaurant | es.a1.irregular_yo | 5/5 | 4/4 | 4 | 0/0 | 4/9 |  |
| s06.C | gemini-4-argon | phone call | es.a1.irregular_yo | 5/4 | 3/3 | 6 | 3/2 | 5/10 |  |
| s06.D | kimi-k3.1-pro | phone call | es.a1.irregular_yo | 5/4 | 4/3 | 5 | 2/2 | 4/8 | * |
| s06.B | claude-opus-5-5 | phone call | es.a1.irregular_yo | 4/- | 4/4 | 3 | 0/2 | 4/10 |  |
| s06.A | claude-opus-5 | phone call | es.a1.irregular_yo | 5/- | 4/3 | 6 | 4/0 | 5/10 |  |
| s07.A | claude-opus-5 | small talk with a neighbour | es.a1.ir_a_inf | 3/- | 4/4 | 3 | 2/2 | 8/10 |  |
| s07.B | claude-opus-5-5 | small talk with a neighbour | es.a1.ir_a_inf | 5/- | 4/4 | 2 | 1/2 | 5/10 |  |
| s07.C | gemini-4-argon | small talk with a neighbour | es.a1.ir_a_inf | 2/- | 4/4 | 3 | 2/0 | 8/9 | * |
| s07.D | kimi-k3.1-pro | small talk with a neighbour | es.a1.ir_a_inf | 4/3 | 4/3 | 3 | 0/3 | 6/9 |  |
| s08 | claude-opus-5-5 | workplace | es.a1.tener_que | 4/- | 4/4 | 3 | 1/0 | 4/9 |  |
| s09.A | kimi-k3.1-pro | problem / complaint | es.a1.direct_object_pronouns | 4/- | 4/3 | 4 | 0/2 | 5/7 |  |
| s09.B | claude-opus-5-5 | problem / complaint | es.a1.direct_object_pronouns | 4/- | 4/4 | 3 | 0/1 | 5/9 | * |
| s09.C | gemini-4-argon | problem / complaint | es.a1.direct_object_pronouns | 3/- | 4/3 | 5 | 1/4 | 7/10 |  |
| s09.D | claude-opus-5 | problem / complaint | es.a1.direct_object_pronouns | 4/- | 4/4 | 3 | 0/2 | 5/9 |  |
| s10 | claude-opus-5-5 | making plans | es.a1.ir_a_inf | 4/- | 4/4 | 4 | 0/1 | 5/8 |  |
| s11 | claude-opus-5-5 | family | es.a1.ir_a_inf | 5/- | 4/4 | 3 | 0/0 | 7/9 |  |
| s12 | claude-opus-5-5 | travel mishap | es.a1.direct_object_pronouns | 5/- | 4/4 | 2 | 0/1 | 7/10 |  |

n=30 Alex scene mean 4.00; judge scene mean 3.83; judge scene values [2, 3, 4]
spearman Alex scene vs judge scene: 0.2
spearman Alex scene vs judge lines: 0.29
spearman Alex scene vs -judge flags: 0.08
spearman Alex scene vs -reviewer dialog errors: 0.28
spearman Alex scene vs -reviewer dialog issues: 0.34
spearman Alex scene vs -gp density: 0.33
lines rated n=14; spearman Alex lines vs judge lines: 0.73
scene exact agreement 15/30, within 1: 28/30
within-group pairs (Alex scene vs judge scene+lines/10): agree 13, disagree 5, tie 18
s02: Alex picked B (claude-opus-5-5); judge top B; reviewer-fewest B
s03: Alex picked C (kimi-k3.1-pro); judge top C; reviewer-fewest C
s04: Alex picked C (claude-opus-5); judge top A; reviewer-fewest A
s06: Alex picked D (kimi-k3.1-pro); judge top B; reviewer-fewest B
s07: Alex picked B (claude-opus-5-5) [corrected 2026-11-18: recorded C was a mis-click, confirmed by Alex]; judge top B; reviewer-fewest D
s09: Alex picked B (claude-opus-5-5); judge top B; reviewer-fewest B

claude-opus-5-5: all n=12 scene 4.42; paired n=6 scene 4.33; lines [4, 4, 4, None, None, None]; picks 3; judge scene 4.00
gemini-4-argon: all n=6 scene 3.00; paired n=6 scene 3.00; lines [3, 3, None, 4, None, None]; picks 0; judge scene 3.33
kimi-k3.1-pro: all n=6 scene 4.33; paired n=6 scene 4.33; lines [4, 5, 3, 4, 3, None]; picks 2; judge scene 4.00
claude-opus-5: all n=6 scene 3.83; paired n=6 scene 3.83; lines [4, None, None, None, None, None]; picks 1; judge scene 3.83

  s07.C   es.a1.ir_a_inf                   density 0.89 (8/9)  Alex scene 2
  s07.A   es.a1.ir_a_inf                   density 0.80 (8/10)  Alex scene 3
  s04.D   es.a1.tener_que                  density 0.78 (7/9)  Alex scene 4
  s11     es.a1.ir_a_inf                   density 0.78 (7/9)  Alex scene 5
  s09.A   es.a1.direct_object_pronouns     density 0.71 (5/7)  Alex scene 4
  s09.C   es.a1.direct_object_pronouns     density 0.70 (7/10)  Alex scene 3
  s12     es.a1.direct_object_pronouns     density 0.70 (7/10)  Alex scene 5
  s04.B   es.a1.tener_que                  density 0.67 (6/9)  Alex scene 3
  s07.D   es.a1.ir_a_inf                   density 0.67 (6/9)  Alex scene 4
  s03.B   es.a1.irregular_yo               density 0.62 (5/8)  Alex scene 2
  s10     es.a1.ir_a_inf                   density 0.62 (5/8)  Alex scene 4
  s02.A   es.a1.tener_que                  density 0.60 (6/10)  Alex scene 3
  s04.C   es.a1.tener_que                  density 0.60 (6/10)  Alex scene 4
  s09.B   es.a1.direct_object_pronouns     density 0.56 (5/9)  Alex scene 4
  s09.D   es.a1.direct_object_pronouns     density 0.56 (5/9)  Alex scene 4
  s03.D   es.a1.irregular_yo               density 0.50 (5/10)  Alex scene 4
  s04.A   es.a1.tener_que                  density 0.50 (5/10)  Alex scene 4
  s06.C   es.a1.irregular_yo               density 0.50 (5/10)  Alex scene 5
  s06.D   es.a1.irregular_yo               density 0.50 (4/8)  Alex scene 5
  s06.A   es.a1.irregular_yo               density 0.50 (5/10)  Alex scene 5
  s07.B   es.a1.ir_a_inf                   density 0.50 (5/10)  Alex scene 5
  s05     es.a1.irregular_yo               density 0.44 (4/9)  Alex scene 5
  s08     es.a1.tener_que                  density 0.44 (4/9)  Alex scene 4
  s01     es.a1.direct_object_pronouns     density 0.40 (4/10)  Alex scene 4
  s02.B   es.a1.tener_que                  density 0.40 (4/10)  Alex scene 5
  s02.D   es.a1.tener_que                  density 0.40 (4/10)  Alex scene 4
  s03.A   es.a1.irregular_yo               density 0.40 (4/10)  Alex scene 3
  s03.C   es.a1.irregular_yo               density 0.40 (4/10)  Alex scene 5
  s06.B   es.a1.irregular_yo               density 0.40 (4/10)  Alex scene 4
  s02.C   es.a1.tener_que                  density 0.30 (3/10)  Alex scene 4

spearman Alex scene vs -forced-use flags (judge+reviewer, dialog): 0.34
Alex scene mean with 0 forced flags 4.22 (n=18), with >=1 3.67 (n=12)
(excl. DOP, whose regex catches articles) density>=0.6 Alex scene 3.40 n=10; <0.6 4.43 n=14
forced flags per dialog: s01=2, s02.A=1, s02.B=0, s02.C=0, s02.D=1, s03.A=1, s03.B=2, s03.C=0, s03.D=1, s04.D=1, s04.C=2, s04.B=2, s04.A=0, s05=0, s06.C=2, s06.D=0, s06.B=0, s06.A=0, s07.A=0, s07.B=0, s07.C=0, s07.D=1, s08=0, s09.A=0, s09.B=1, s09.C=0, s09.D=0, s10=0, s11=0, s12=0