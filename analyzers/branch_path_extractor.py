"""
BranchPath Extractor — moteur de parcours statique (Priorité 1, incrément 1)
============================================================================
Pour chaque méthode PHP, reconstruit TOUS les chemins statiques menant à un
terminal (return / throw / délégation), chacun avec la conjonction COMPLÈTE de
ses gardes (négations comprises) et ses preuves source. Remplace l'extraction
regex à plat qui écrasait des états finaux hétérogènes sur un nœud deviné.

Propriétés : statique, déterministe, additif, fonction pure, lecture seule.
**Aucune erreur silencieuse** : ce que le moteur ne tranche pas est signalé
(`unresolved`, `final_state_unresolved_reason`, `reachability`, troncature).

Amendements (voir config/branch_paths.yaml et tests/fixtures/php/expected/README.md) :
- A1 : pas de fausse contradiction (journal d'assignations + passage par appel).
- A2 : zéro métier dans le moteur — extracteurs d'état final déclarés en config.
- A4 : plafond `max_paths_per_method` (troncature explicite).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import tree_sitter_php as tsphp
from tree_sitter import Language, Parser

from ir.schema import Guard, BranchPath, MethodBranchMap

PHP_LANGUAGE = Language(tsphp.language_php())
DEFAULT_MAX_PATHS = 500

# ── Configuration (A2 / A4) ──────────────────────────────────────────────────


@dataclass
class _Extractor:
    call: str
    arg: int = 0


@dataclass
class BranchPathConfig:
    """Extracteurs d'état final (A2) + plafond de chemins (A4). Les extracteurs
    ne vivent QUE dans la config, jamais dans le moteur."""
    final_state_extractors: list[_Extractor] = field(default_factory=list)
    max_paths: int = DEFAULT_MAX_PATHS


def load_config(path: str | Path) -> BranchPathConfig:
    import yaml
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    extr = [
        _Extractor(call=str(e["call"]), arg=int(e.get("arg", 0)))
        for e in (data.get("final_state_extractors") or [])
    ]
    return BranchPathConfig(
        final_state_extractors=extr,
        max_paths=int(data.get("max_paths_per_method", DEFAULT_MAX_PATHS)),
    )


# ── Helpers AST (lecture seule) ──────────────────────────────────────────────


def _txt(node, src: bytes) -> str:
    return src[node.start_byte:node.end_byte].decode("utf-8", "replace")


def _line(node) -> int:
    return node.start_point[0] + 1


def _norm(s: str) -> str:
    return " ".join(s.split())


def _named(node, skip_comments: bool = True) -> list:
    out = []
    for c in node.children:
        if not c.is_named:
            continue
        if skip_comments and c.type == "comment":
            continue
        out.append(c)
    return out


def _cond_text(paren_node, src: bytes) -> str:
    """Texte intérieur d'une parenthesized_expression : `($a == 1)` → `$a == 1`."""
    inner = next((c for c in paren_node.children if c.is_named), None)
    return _norm(_txt(inner if inner is not None else paren_node, src))


_EQ_RE = re.compile(r"^\$([A-Za-z_]\w*)\s*(===|==|!=|<>)\s*(.+)$")


def _parse_eq(raw: str) -> Optional[tuple[str, bool, str]]:
    """`$x == 'A'` → ('x', True, "'A'") ; None si pas une égalité sur variable
    locale simple (left ≠ `$nom` → propriété/tableau/appel non concernés)."""
    m = _EQ_RE.match(raw.strip())
    if not m:
        return None
    var, op, rhs = m.group(1), m.group(2), m.group(3).strip()
    return var, op in ("==", "==="), rhs


# ── État de chemin (immuable par copie) ──────────────────────────────────────


@dataclass
class _State:
    guards: list = field(default_factory=list)
    calls: list = field(default_factory=list)
    unresolved: list = field(default_factory=list)
    evidence: list = field(default_factory=list)
    fallthrough: bool = False


def _extend(s: _State, *, guards=None, calls=None, unresolved=None,
            evidence=None, fallthrough=None) -> _State:
    return _State(
        guards=s.guards + list(guards or []),
        calls=s.calls + list(calls or []),
        unresolved=s.unresolved + list(unresolved or []),
        evidence=s.evidence + list(evidence or []),
        fallthrough=s.fallthrough if fallthrough is None else fallthrough,
    )


# ── Moteur par méthode ───────────────────────────────────────────────────────


class _MethodWalker:
    def __init__(self, src: bytes, config: BranchPathConfig,
                 assign_lines: dict, arg_lines: dict):
        self.src = src
        self.config = config
        self.assign_lines = assign_lines
        self.arg_lines = arg_lines
        self.paths: list[BranchPath] = []
        self.truncated = False
        self._finally_stack: list[list[str]] = []

    # — émission des terminaux —

    def _emit(self, bp: BranchPath) -> None:
        if self.truncated:
            return
        if len(self.paths) >= self.config.max_paths:
            self.truncated = True
            return
        self.paths.append(bp)

    def _finally_calls(self) -> list[str]:
        out: list[str] = []
        for layer in self._finally_stack:
            out.extend(layer)
        return out

    def _emit_return(self, stmt, state: _State) -> None:
        expr = next((c for c in stmt.children
                     if c.is_named and c.type != "comment"), None)
        final_state, raw, reason = self._extract_final_state(expr)
        bp = BranchPath(
            final_state=final_state,
            terminal_kind="return",
            final_state_raw=raw,
            final_state_unresolved_reason=reason,
            return_line=_line(stmt),
            guards=list(state.guards),
            calls=state.calls + self._finally_calls(),
            unresolved=list(state.unresolved),
            evidence_lines=list(state.evidence),
            fallthrough=state.fallthrough,
        )
        self._apply_contradiction(bp)
        self._emit(bp)

    def _emit_throw(self, throw_node, stmt, state: _State) -> None:
        obj = next((c for c in throw_node.children
                    if c.type == "object_creation_expression"), None)
        exc_type = None
        if obj is not None:
            tnode = next((c for c in obj.children
                          if c.type in ("qualified_name", "name")), None)
            if tnode is not None:
                exc_type = _norm(_txt(tnode, self.src))
        bp = BranchPath(
            final_state=None,
            terminal_kind="throw",
            exception_type=exc_type,
            final_state_raw=_norm(_txt(throw_node, self.src)),
            final_state_unresolved_reason=None,
            return_line=_line(stmt),
            guards=list(state.guards),
            calls=state.calls + self._finally_calls(),
            unresolved=list(state.unresolved),
            evidence_lines=list(state.evidence),
            fallthrough=state.fallthrough,
        )
        self._apply_contradiction(bp)
        self._emit(bp)

    # — extraction d'état final (A2) —

    def _extract_final_state(self, expr):
        """→ (final_state, final_state_raw, reason). final_state non None ⇒ raw None."""
        if expr is None:
            return None, "", "void_return"
        t = expr.type
        if t == "string":
            return self._string_content(expr), None, None
        if t == "name":
            return _norm(_txt(expr, self.src)), None, None
        if t == "class_constant_access_expression":
            nm = [c for c in expr.children if c.type == "name"]
            if nm:
                return _norm(_txt(nm[-1], self.src)), None, None
            return _norm(_txt(expr, self.src)), None, None
        if t in ("member_call_expression", "scoped_call_expression",
                 "function_call_expression"):
            val = self._apply_extractor(expr)
            if val is not None:
                return val, None, None
            return None, _norm(_txt(expr, self.src)), "no_extractor_match"
        return None, _norm(_txt(expr, self.src)), "non_literal_expression"

    def _apply_extractor(self, call_node) -> Optional[str]:
        name = call_node.child_by_field_name("name")
        if name is None or name.type != "name":
            return None
        callee = _txt(name, self.src)
        args = call_node.child_by_field_name("arguments")
        arg_nodes = [c for c in args.children if c.type == "argument"] if args else []
        for ex in self.config.final_state_extractors:
            if ex.call == callee and 0 <= ex.arg < len(arg_nodes):
                inner = next((c for c in arg_nodes[ex.arg].children if c.is_named), None)
                if inner is not None and inner.type == "string":
                    return self._string_content(inner)
        return None

    def _string_content(self, string_node) -> str:
        c = next((x for x in string_node.children if x.type == "string_content"), None)
        if c is not None:
            return _txt(c, self.src)
        return _txt(string_node, self.src).strip("'\"")

    # — détection de contradiction (A1) —

    def _apply_contradiction(self, bp: BranchPath) -> None:
        guards = bp.guards
        for i in range(len(guards)):
            for j in range(i + 1, len(guards)):
                if self._contradicts(guards[i], guards[j]):
                    bp.reachability = "unreachable_contradiction"
                    bp.feasibility = "infeasible"
                    return

    def _contradicts(self, g1: Guard, g2: Guard) -> bool:
        if g1.kind not in ("predicate", "switch_case"):
            return False
        if g2.kind not in ("predicate", "switch_case"):
            return False
        if g1.op == "in" or g2.op == "in":
            return False
        e1, e2 = _parse_eq(g1.raw), _parse_eq(g2.raw)
        # cas B : garde identique à négation opposée
        if g1.raw == g2.raw and g1.negated != g2.negated:
            if e1 and self._changed_between(e1[0], g1.line, g2.line):
                return False
            return True
        # cas A : même variable locale, deux == à des littéraux distincts
        if not (e1 and e2):
            return False
        var1, eq1, lit1 = e1
        var2, eq2, lit2 = e2
        if var1 != var2:
            return False
        if g1.negated or g2.negated or not (eq1 and eq2):
            return False
        if lit1 == lit2:
            return False
        if self._changed_between(var1, g1.line, g2.line):
            return False
        return True

    def _changed_between(self, var: str, l1: int, l2: int) -> bool:
        lo, hi = sorted((l1, l2))
        for ln in self.assign_lines.get(var, ()):
            if lo < ln < hi:
                return True
        for ln in self.arg_lines.get(var, ()):
            if lo < ln < hi:
                return True
        return False

    def _mk_guard(self, raw: str, line: int, negated: bool, kind: str) -> Guard:
        g = Guard(raw=raw, negated=negated, line=line, kind=kind)
        e = _parse_eq(raw)
        if e and e[0] in self.assign_lines:
            var = e[0]
            defined = [a for a in self.assign_lines[var] if a <= line]
            after = [a for a in self.assign_lines[var] if a > line]
            if defined:
                g.defined_at_line = max(defined)
            if after:
                g.reassigned_after_line = min(after)
        return g

    # — marche (walk) —

    def run(self, body_stmts: list, state: _State) -> list[_State]:
        return self._walk(body_stmts, [state], in_loop=False)

    def _walk(self, stmts: list, states: list[_State], in_loop: bool) -> list[_State]:
        active = list(states)
        for stmt in stmts:
            if self.truncated or not active:
                return [] if self.truncated else active
            active = self._apply(stmt, active, in_loop)
        return active

    def _apply(self, stmt, states: list[_State], in_loop: bool) -> list[_State]:
        t = stmt.type
        if t == "return_statement":
            for s in states:
                self._emit_return(stmt, s)
            return []
        throw = self._as_throw(stmt)
        if throw is not None:
            for s in states:
                self._emit_throw(throw, stmt, s)
            return []
        if t == "if_statement":
            out: list[_State] = []
            for s in states:
                out.extend(self._apply_if(stmt, s, in_loop))
            return out
        if t == "switch_statement":
            out = []
            for s in states:
                out.extend(self._apply_switch(stmt, s, in_loop))
            return out
        if t in ("foreach_statement", "while_statement", "for_statement",
                 "do_statement"):
            out = []
            for s in states:
                out.extend(self._apply_loop(stmt, s))
            return out
        if t == "try_statement":
            out = []
            for s in states:
                out.extend(self._apply_try(stmt, s, in_loop))
            return out
        if t == "compound_statement":
            out = []
            for s in states:
                out.extend(self._walk(_named(stmt), [s], in_loop))
            return out
        if t == "expression_statement":
            return [self._apply_expression(stmt, s) for s in states]
        if t in ("break_statement", "continue_statement"):
            return states
        return states

    def _as_throw(self, stmt):
        if stmt.type in ("throw_expression", "throw_statement"):
            return stmt
        if stmt.type == "expression_statement":
            child = next((c for c in stmt.children if c.is_named), None)
            if child is not None and child.type == "throw_expression":
                return child
        return None

    # — appels (calls / unresolved) —

    def _apply_expression(self, stmt, state: _State) -> _State:
        expr = next((c for c in stmt.children if c.is_named), None)
        if expr is None:
            return state
        call = self._main_call(expr)
        if call is None:
            return state
        return self._classify_call(call, state)

    def _main_call(self, expr):
        if expr.type in ("member_call_expression", "scoped_call_expression",
                         "function_call_expression"):
            return expr
        if expr.type == "assignment_expression":
            rhs = expr.child_by_field_name("right")
            if rhs is not None and rhs.type in (
                    "member_call_expression", "scoped_call_expression",
                    "function_call_expression"):
                return rhs
        return None

    def _classify_call(self, call, state: _State) -> _State:
        line = _line(call)
        text = _norm(_txt(call, self.src))
        if self._is_dynamic(call):
            return _extend(state, unresolved=[f"dynamic_dispatch:{text}@L{line}"])
        if self._is_service_locator(call):
            return _extend(state, unresolved=[f"service_locator:{text}@L{line}"])
        return _extend(state, calls=[self._call_label(call)])

    def _is_dynamic(self, call) -> bool:
        name = call.child_by_field_name("name")
        if name is not None and name.type != "name":
            return True
        if call.type == "function_call_expression":
            fn = call.child_by_field_name("function")
            if fn is not None and _txt(fn, self.src) in (
                    "call_user_func", "call_user_func_array"):
                return True
        return False

    def _is_service_locator(self, call) -> bool:
        cur = call.child_by_field_name("object")
        while cur is not None and cur.type in (
                "member_call_expression", "scoped_call_expression"):
            nm = cur.child_by_field_name("name")
            if nm is not None and nm.type == "name" and _txt(nm, self.src) == "get":
                args = cur.child_by_field_name("arguments")
                arg_nodes = [c for c in args.children if c.type == "argument"] if args else []
                if len(arg_nodes) == 1:
                    inner = next((c for c in arg_nodes[0].children if c.is_named), None)
                    if inner is not None and inner.type == "string":
                        return True
            cur = cur.child_by_field_name("object")
        return False

    def _call_label(self, call) -> str:
        args = call.child_by_field_name("arguments")
        end = args.start_byte if args is not None else call.end_byte
        return _norm(self.src[call.start_byte:end].decode("utf-8", "replace"))

    def _collect_call_labels(self, stmts: list) -> list[str]:
        labels: list[str] = []
        for stmt in stmts:
            if stmt.type == "expression_statement":
                expr = next((c for c in stmt.children if c.is_named), None)
                call = self._main_call(expr) if expr is not None else None
                if call is not None and not self._is_dynamic(call) \
                        and not self._is_service_locator(call):
                    labels.append(self._call_label(call))
        return labels

    # — if / elseif / else —

    def _if_branches(self, if_node):
        """→ liste ordonnée (cond_text|None, cond_line|None, body_stmts)."""
        branches = []
        paren = next((c for c in if_node.children
                      if c.type == "parenthesized_expression"), None)
        body = next((c for c in if_node.children
                     if c.type == "compound_statement"), None)
        branches.append((_cond_text(paren, self.src), _line(paren), _named(body) if body else []))
        for c in if_node.children:
            if c.type == "else_if_clause":
                p = next((x for x in c.children
                          if x.type == "parenthesized_expression"), None)
                b = next((x for x in c.children
                          if x.type == "compound_statement"), None)
                branches.append((_cond_text(p, self.src), _line(p), _named(b) if b else []))
            elif c.type == "else_clause":
                b = next((x for x in c.children
                          if x.type == "compound_statement"), None)
                branches.append((None, None, _named(b) if b else []))
        return branches

    def _apply_if(self, if_node, state: _State, in_loop: bool) -> list[_State]:
        kind = "loop_context" if in_loop else "predicate"
        branches = self._if_branches(if_node)
        has_else = branches[-1][0] is None
        if_line = _line(if_node)

        ordered = []  # (cond_text|None, cond_line, terminates, ft_states)
        neg_prefix: list[Guard] = []
        for cond, cline, body in branches:
            if cond is not None:
                entry = neg_prefix + [self._mk_guard(cond, cline, False, kind)]
            else:
                entry = list(neg_prefix)
            ft = self._walk(body, [_extend(state, guards=entry)], in_loop)
            terminates = (len(ft) == 0) and not self.truncated
            ordered.append((cond, cline, terminates, ft))
            if cond is not None:
                neg_prefix = neg_prefix + [self._mk_guard(cond, cline, True, kind)]

        if not has_else:
            ordered.append((None, None, False, [_extend(state, guards=neg_prefix)]))

        if self.truncated:
            return []

        continuing = [o for o in ordered if not o[2]]
        terminating = [o for o in ordered if o[2]]
        C, T = len(continuing), len(terminating)

        if C == 0:
            return []                       # if exhaustif-terminant : suite morte
        if C == 1:
            return list(continuing[0][3])   # conjonction complète (+ appels du corps)
        if T == 0:
            return [state]                  # partition complète : fusion sans perte
        # T>=1 et C>=2 : fusion AVEC perte (préfixe = négations terminantes EN TÊTE)
        lead: list[Guard] = []
        for cond, cline, terminates, _ft in ordered:
            if terminates and cond is not None:
                lead.append(self._mk_guard(cond, cline, True, kind))
            else:
                break
        return [_extend(state, guards=lead,
                        unresolved=[f"merged_branches@L{if_line}"])]

    # — switch —

    def _switch_items(self, switch_node):
        block = next((c for c in switch_node.children
                      if c.type == "switch_block"), None)
        items = []  # (is_default, value_node|None, label_line, body_stmts)
        if block is None:
            return items
        for c in block.children:
            if c.type == "case_statement":
                nm = _named(c)
                value_node = nm[0] if nm else None
                body = nm[1:] if nm else []
                items.append((False, value_node, _line(c), body))
            elif c.type == "default_statement":
                items.append((True, None, _line(c), _named(c)))
        return items

    def _apply_switch(self, switch_node, state: _State, in_loop: bool) -> list[_State]:
        paren = next((c for c in switch_node.children
                      if c.type == "parenthesized_expression"), None)
        subject = _cond_text(paren, self.src) if paren else ""
        items = self._switch_items(switch_node)
        if subject == "true":
            return self._apply_switch_true(items, state, in_loop)
        return self._apply_switch_value(subject, items, state, in_loop)

    def _apply_switch_value(self, subject, items, state, in_loop) -> list[_State]:
        all_vals = [self._literal(v) for d, v, l, b in items if not d and v is not None]

        def fmt(vals):
            return "{" + ", ".join(self._quote(x) for x in vals) + "}"

        cont: list[_State] = []
        pending: list[tuple] = []   # (value, line) labels empilés corps vide
        has_default = any(d for d, v, l, b in items)
        for idx, (is_default, value_node, label_line, body) in enumerate(items):
            if not is_default and not body:
                pending.append((self._literal(value_node), label_line))
                continue
            if is_default:
                vals = [x for x in all_vals]
                guard = Guard(raw=f"{subject} ∈ {fmt(vals)}", negated=True,
                              line=label_line, kind="switch_case", op="in",
                              value=[t for t, _ in vals])
                evidence = [l for d, v, l, b in items if not d]
                fallthrough = False
            else:
                group = pending + [(self._literal(value_node), label_line)]
                pending = []
                if len(group) > 1:
                    vals = [v for v, l in group]
                    guard = Guard(raw=f"{subject} ∈ {fmt(vals)}", negated=False,
                                  line=group[0][1], kind="switch_case",
                                  op="in", value=[t for t, _ in vals])
                    evidence = [l for v, l in group]
                    fallthrough = True
                else:
                    v, l = group[0]
                    guard = Guard(raw=f"{subject} == {self._quote(v)}", negated=False,
                                  line=l, kind="switch_case")
                    evidence = [l]
                    fallthrough = False
            self._emit_switch_entry(idx, items, state, guard, evidence,
                                    fallthrough, in_loop)
        if not has_default and all_vals:
            vals = [x for x in all_vals]
            guard = Guard(raw=f"{subject} ∈ {fmt(vals)}", negated=True,
                          line=items[0][2], kind="switch_case", op="in",
                          value=[t for t, _ in vals])
            cont.append(_extend(state, guards=[guard]))
        return cont

    def _emit_switch_entry(self, idx, items, state, guard, evidence,
                           fallthrough, in_loop) -> None:
        """Exécute les corps à partir de `idx`, en suivant le fallthrough des
        corps non terminants, puis émet le(s) terminal(aux)."""
        labels = list(evidence)
        combined: list = []
        k = idx
        while k < len(items):
            combined.extend(items[k][3])
            if self._body_terminates(items[k][3]):
                break
            k += 1
            if k >= len(items):
                break
            labels.append(items[k][2])
            fallthrough = True
        exec_state = _extend(state, guards=[guard], evidence=labels,
                             fallthrough=fallthrough)
        self._walk(combined, [exec_state], in_loop)

    def _body_terminates(self, body: list) -> bool:
        if not body:
            return False
        last = body[-1]
        if last.type in ("return_statement", "break_statement"):
            return True
        if self._as_throw(last) is not None:
            return True
        return False

    def _apply_switch_true(self, items, state, in_loop) -> list[_State]:
        neg_prefix: list[Guard] = []
        has_default = any(d for d, v, l, b in items)
        for idx, (is_default, value_node, label_line, body) in enumerate(items):
            if is_default:
                # default = conjonction des négations de tous les case (seul lui accumule)
                entry = list(neg_prefix)
            else:
                # un case switch(true) ne porte QUE sa propre condition (oracle A3)
                raw = _norm(_txt(value_node, self.src))
                entry = [Guard(raw=raw, negated=False,
                               line=label_line, kind="switch_true")]
            exec_state = _extend(state, guards=entry)
            # fallthrough des corps non terminants
            combined, k = [], idx
            while k < len(items):
                combined.extend(items[k][3])
                if self._body_terminates(items[k][3]):
                    break
                k += 1
                if k >= len(items):
                    break
            self._walk(combined, [exec_state], in_loop)
            if not is_default:
                neg_prefix = neg_prefix + [Guard(
                    raw=_norm(_txt(value_node, self.src)), negated=True,
                    line=label_line, kind="switch_true")]
        if not has_default:
            return [_extend(state, guards=neg_prefix)]
        return []

    @staticmethod
    def _quote(v) -> str:
        val, is_str = v if isinstance(v, tuple) else (v, True)
        return f"'{val}'" if is_str else str(val)

    def _literal(self, node):
        if node is None:
            return ("", True)
        if node.type == "string":
            return (self._string_content(node), True)
        return (_norm(_txt(node, self.src)), False)

    # — boucles —

    def _apply_loop(self, loop_node, state: _State) -> list[_State]:
        body = next((c for c in loop_node.children
                     if c.type == "compound_statement"), None)
        if body is not None:
            self._walk(_named(body), [state], in_loop=True)
        return [state]   # après la boucle : aucun prédicat de boucle porté

    # — try / catch / finally —

    def _apply_try(self, try_node, state: _State, in_loop: bool) -> list[_State]:
        bodies = [c for c in try_node.children if c.type == "compound_statement"]
        try_body = bodies[0] if bodies else None
        catches = [c for c in try_node.children if c.type == "catch_clause"]
        finally_node = next((c for c in try_node.children
                             if c.type == "finally_clause"), None)
        finally_calls: list[str] = []
        if finally_node is not None:
            fbody = next((c for c in finally_node.children
                          if c.type == "compound_statement"), None)
            if fbody is not None:
                finally_calls = self._collect_call_labels(_named(fbody))

        self._finally_stack.append(finally_calls)
        try_ft = self._walk(_named(try_body), [state], in_loop) if try_body else [state]
        catch_cont: list[_State] = []
        for catch in catches:
            tl = next((c for c in catch.children if c.type == "type_list"), None)
            var = next((c for c in catch.children if c.type == "variable_name"), None)
            type_txt = _norm(_txt(tl, self.src)) if tl is not None else "?"
            var_txt = _txt(var, self.src) if var is not None else "$e"
            guard = Guard(raw=f"⟨catch {type_txt} {var_txt}⟩", negated=False,
                          line=_line(catch), kind="exception_path")
            cbody = next((c for c in catch.children
                          if c.type == "compound_statement"), None)
            cstate = _extend(state, guards=[guard])
            catch_cont.extend(
                self._walk(_named(cbody), [cstate], in_loop) if cbody else [cstate])
        self._finally_stack.pop()

        result = []
        for s in try_ft + catch_cont:
            result.append(_extend(s, calls=finally_calls))
        return result


# ── Pré-scan assignations / passages par appel (A1) ──────────────────────────


def _prescan(method_node, src: bytes) -> tuple[dict, dict]:
    assign_lines: dict[str, list[int]] = {}
    arg_lines: dict[str, set[int]] = {}
    stack = [method_node]
    while stack:
        n = stack.pop()
        if n.type == "assignment_expression":
            left = n.child_by_field_name("left")
            if left is not None and left.type == "variable_name":
                var = _txt(left, src).lstrip("$")
                assign_lines.setdefault(var, []).append(_line(n))
        elif n.type == "arguments":
            for a in n.children:
                if a.type != "argument":
                    continue
                inner = next((c for c in a.children if c.is_named), None)
                if inner is not None and inner.type == "variable_name":
                    var = _txt(inner, src).lstrip("$")
                    arg_lines.setdefault(var, set()).add(_line(n.parent))
        stack.extend(n.children)
    for v in assign_lines:
        assign_lines[v] = sorted(assign_lines[v])
    return assign_lines, arg_lines


# ── API publique ─────────────────────────────────────────────────────────────


def _sort_key(bp: BranchPath):
    return (
        bp.return_line,
        bp.final_state is None,
        bp.final_state or "",
        tuple((g.line, g.raw, g.negated) for g in bp.guards),
    )


def extract_branch_paths(
    source: str | Path,
    config: Optional[BranchPathConfig] = None,
    method: Optional[str] = None,
) -> list[MethodBranchMap]:
    """Tous les chemins statiques des méthodes d'un fichier PHP.

    `config` fournit les extracteurs d'état final (A2) et le plafond (A4).
    `method` restreint à une seule méthode (nom exact)."""
    cfg = config or BranchPathConfig()
    src = Path(source).read_bytes()
    tree = Parser(PHP_LANGUAGE).parse(src)

    methods = []
    stack = [tree.root_node]
    while stack:
        n = stack.pop()
        if n.type == "method_declaration":
            methods.append(n)
        stack.extend(n.children)
    methods.sort(key=lambda m: m.start_byte)

    results: list[MethodBranchMap] = []
    for m in methods:
        name_node = next((c for c in m.children if c.type == "name"), None)
        if name_node is None:
            continue
        name = _txt(name_node, src)
        if method is not None and name != method:
            continue
        body = next((c for c in m.children if c.type == "compound_statement"), None)
        if body is None:
            continue
        assign_lines, arg_lines = _prescan(m, src)
        walker = _MethodWalker(src, cfg, assign_lines, arg_lines)
        walker.run(_named(body), _State())
        paths = sorted(walker.paths, key=_sort_key)
        results.append(MethodBranchMap(
            method=name,
            truncated=walker.truncated,
            max_paths=cfg.max_paths if walker.truncated else None,
            paths=paths,
        ))
    return results
