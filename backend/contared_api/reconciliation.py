from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal


Side = Literal["bank", "books"]
Rule = Literal[
    "reference_amount",
    "amount_date",
    "reference_date_group",
    "date_amount_group",
    "reference_amount_mismatch",
    "ambiguous",
    "unmatched",
]
MAX_GROUP_SIZE = 3
MAX_GROUP_CANDIDATES = 2500
MAX_PAIR_COMPARISONS = 25000


@dataclass(frozen=True)
class Movement:
    id: str
    account_id: str
    side: Side
    transaction_date: date
    amount: Decimal
    reference: str | None = None


@dataclass(frozen=True)
class Proposal:
    rule: Rule
    bank_ids: tuple[str, ...]
    book_ids: tuple[str, ...]
    explanation: str


def propose_reconciliation(
    bank_movements: list[Movement],
    book_movements: list[Movement],
    *, max_group_size=MAX_GROUP_SIZE, allow_date_groups=False,
) -> list[Proposal]:
    movements = bank_movements + book_movements
    if any(movement.side != "bank" for movement in bank_movements):
        raise ValueError("bank_movements solo puede contener movimientos bancarios.")
    if any(movement.side != "books" for movement in book_movements):
        raise ValueError("book_movements solo puede contener movimientos contables.")
    if len({movement.id for movement in movements}) != len(movements):
        raise ValueError("Los identificadores de movimientos deben ser Ãºnicos.")
    if len({movement.account_id for movement in movements}) > 1:
        raise ValueError("Solo se pueden comparar movimientos de la misma cuenta.")
    if any(
        not isinstance(movement.amount, Decimal) or not movement.amount.is_finite()
        for movement in movements
    ):
        raise ValueError("Los montos deben ser valores Decimal finitos.")

    proposals: list[Proposal] = []
    claimed_bank: set[str] = set()
    claimed_books: set[str] = set()

    def consume_pairs(rule: Rule, predicate, explanation, candidate_key) -> None:
        available_bank = [item for item in bank_movements if item.id not in claimed_bank]
        available_books = [item for item in book_movements if item.id not in claimed_books]
        for banks, books in _pair_components(
            available_bank, available_books, predicate, candidate_key
        ):
            claimed_bank.update(item.id for item in banks)
            claimed_books.update(item.id for item in books)
            if len(banks) == len(books) == 1:
                bank, book = banks[0], books[0]
                proposals.append(
                    Proposal(rule, (bank.id,), (book.id,), explanation(bank, book))
                )
            else:
                proposals.append(
                    Proposal(
                        "ambiguous",
                        tuple(item.id for item in banks),
                        tuple(item.id for item in books),
                        "Hay varios candidatos compatibles; requiere revisiÃ³n manual.",
                    )
                )

    consume_pairs(
        "reference_amount",
        lambda bank, book: bool(bank.reference)
        and bank.reference == book.reference
        and bank.amount == book.amount,
        lambda bank, book: (
            "Referencia y monto exactos. "
            f"Revisar fechas: banco {bank.transaction_date.isoformat()}, "
            f"libros {book.transaction_date.isoformat()}."
        ),
        lambda movement: (movement.reference, movement.amount)
        if movement.reference
        else None,
    )
    consume_pairs(
        "amount_date",
        lambda bank, book: bank.amount == book.amount
        and bank.transaction_date == book.transaction_date,
        lambda bank, book: (
            "Fecha y monto exactos; la referencia difiere o no estÃ¡ informada "
            f"(banco {bank.transaction_date.isoformat()}, "
            f"libros {book.transaction_date.isoformat()}). "
            "El candidato es Ãºnico en ambos lados."
        ),
        lambda movement: (movement.transaction_date, movement.amount),
    )

    remaining_bank = [item for item in bank_movements if item.id not in claimed_bank]
    remaining_books = [item for item in book_movements if item.id not in claimed_books]
    for (bank_ids, book_ids), ambiguous in _group_components(
        remaining_bank, remaining_books, max_group_size=max_group_size
    ):
        claimed_bank.update(bank_ids)
        claimed_books.update(book_ids)
        proposals.append(
            Proposal(
                "ambiguous" if ambiguous else "reference_date_group",
                bank_ids,
                book_ids,
                (
                    "Hay varias agrupaciones posibles por referencia, fecha y monto; "
                    "requiere revisiÃ³n manual."
                    if ambiguous
                    else f"Referencia y fecha exactas; agrupaciÃ³n limitada a {max_group_size} partidas."
                ),
            )
        )

    if allow_date_groups:
        remaining_bank = [item for item in bank_movements if item.id not in claimed_bank]
        remaining_books = [item for item in book_movements if item.id not in claimed_books]
        for (bank_ids, book_ids), ambiguous in _group_components(
            remaining_bank, remaining_books, same_day_only=True, max_group_size=max_group_size
        ):
            claimed_bank.update(bank_ids); claimed_books.update(book_ids)
            proposals.append(Proposal(
                "ambiguous" if ambiguous else "date_amount_group", bank_ids, book_ids,
                "Varias sumas posibles o límite de búsqueda alcanzado; requiere revisión."
                if ambiguous else "Fecha, signo y suma exactos; agrupación única sin reutilizar movimientos."
            ))

    consume_pairs(
        "reference_amount_mismatch",
        lambda bank, book: bool(bank.reference)
        and bank.reference == book.reference
        and bank.amount != book.amount,
        lambda bank, book: (
            "La referencia coincide, pero los montos son distintos "
            f"(banco {bank.transaction_date.isoformat()}, "
            f"libros {book.transaction_date.isoformat()}). "
            "Es una diferencia, no una coincidencia confirmable."
        ),
        lambda movement: movement.reference if movement.reference else None,
    )

    for movement in bank_movements:
        if movement.id not in claimed_bank:
            proposals.append(
                Proposal("unmatched", (movement.id,), (), "Sin contraparte identificada.")
            )
    for movement in book_movements:
        if movement.id not in claimed_books:
            proposals.append(
                Proposal("unmatched", (), (movement.id,), "Sin contraparte identificada.")
            )
    return proposals


def _pair_components(bank_movements, book_movements, predicate, candidate_key):
    bank_groups = defaultdict(list)
    book_groups = defaultdict(list)
    for movement in bank_movements:
        key = candidate_key(movement)
        if key is not None:
            bank_groups[key].append(movement)
    for movement in book_movements:
        key = candidate_key(movement)
        if key is not None:
            book_groups[key].append(movement)

    components = []
    comparisons = 0
    for key in bank_groups.keys() & book_groups.keys():
        banks, books = bank_groups[key], book_groups[key]
        comparisons += len(banks) * len(books)
        if comparisons > MAX_PAIR_COMPARISONS:
            components.append((banks, books))
            continue
        graph: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
        for bank in banks:
            for book in books:
                if predicate(bank, book):
                    bank_key, book_key = ("bank", bank.id), ("books", book.id)
                    graph[bank_key].add(book_key)
                    graph[book_key].add(bank_key)
        visited: set[tuple[str, str]] = set()
        for node in graph:
            if node in visited:
                continue
            pending = [node]
            visited.add(node)
            bank_ids, book_ids = set(), set()
            while pending:
                current = pending.pop()
                (bank_ids if current[0] == "bank" else book_ids).add(current[1])
                for neighbor in graph[current]:
                    if neighbor not in visited:
                        visited.add(neighbor)
                        pending.append(neighbor)
            components.append(
                (
                    [item for item in banks if item.id in bank_ids],
                    [item for item in books if item.id in book_ids],
                )
            )
    return components


def suggest_same_day_groups(bank_movements, book_movements):
    """Find reviewable one-to-many groups without requiring a shared reference."""
    return _group_components(bank_movements, book_movements, same_day_only=True, max_group_size=12)


def _group_components(bank_movements, book_movements, *, same_day_only=False, max_group_size=MAX_GROUP_SIZE):
    bank_groups = defaultdict(list)
    book_groups = defaultdict(list)
    for movements, groups in ((bank_movements, bank_groups), (book_movements, book_groups)):
        for movement in movements:
            if same_day_only and movement.amount != 0:
                groups[(movement.transaction_date, movement.amount > 0)].append(movement)
            elif not same_day_only and movement.reference:
                groups[(movement.reference, movement.transaction_date, movement.amount > 0)].append(movement)

    result = []
    for key in bank_groups.keys() & book_groups.keys():
        banks = bank_groups[key]
        books = book_groups[key]
        candidates = []
        search_exceeded = False
        combinations_examined = 0
        for singletons, grouped, bank_is_singleton in (
            (banks, books, True),
            (books, banks, False),
        ):
            for singleton in singletons:
                eligible = sorted((item for item in grouped if item.amount * singleton.amount > 0
                                   and abs(item.amount) <= abs(singleton.amount)),
                                  key=lambda item: (-abs(item.amount), item.id))
                target = abs(singleton.amount)
                suffix = [Decimal(0)] * (len(eligible) + 1)
                for index in range(len(eligible) - 1, -1, -1):
                    suffix[index] = suffix[index + 1] + abs(eligible[index].amount)
                stack = [(0, target, ())]
                while stack and not search_exceeded:
                    first, remaining, selected = stack.pop()
                    if len(selected) >= max_group_size or remaining > suffix[first]:
                        continue
                    for index in range(first, len(eligible)):
                        combinations_examined += 1
                        if combinations_examined > MAX_GROUP_CANDIDATES:
                            search_exceeded = True; break
                        item = eligible[index]; amount = abs(item.amount)
                        if amount > remaining: continue
                        ids = (*selected, item.id)
                        if amount == remaining:
                            if len(ids) >= 2:
                                grouped_ids = tuple(sorted(ids))
                                candidates.append(((singleton.id,), grouped_ids) if bank_is_singleton
                                                  else (grouped_ids, (singleton.id,)))
                        elif index + 1 < len(eligible) and len(ids) < max_group_size:
                            stack.append((index + 1, remaining - amount, ids))
                if search_exceeded: break
            if search_exceeded: break

        if search_exceeded:
            result.append(
                (
                    (tuple(sorted(item.id for item in banks)),
                     tuple(sorted(item.id for item in books))),
                    True,
                )
            )
            continue
        if not candidates:
            continue
        participants = defaultdict(set)
        for index, (bank_ids, book_ids) in enumerate(candidates):
            for movement_id in bank_ids:
                participants[("bank", movement_id)].add(index)
            for movement_id in book_ids:
                participants[("books", movement_id)].add(index)
        candidate_graph = defaultdict(set)
        for indexes in participants.values():
            for index in indexes:
                candidate_graph[index].update(indexes - {index})
        visited = set()
        for index in range(len(candidates)):
            if index in visited:
                continue
            pending = [index]
            component = set()
            while pending:
                current = pending.pop()
                if current in component:
                    continue
                component.add(current)
                pending.extend(candidate_graph[current] - component)
            visited.update(component)
            bank_ids = tuple(sorted({
                movement_id
                for candidate_index in component
                for movement_id in candidates[candidate_index][0]
            }))
            book_ids = tuple(sorted({
                movement_id
                for candidate_index in component
                for movement_id in candidates[candidate_index][1]
            }))
            result.append(((bank_ids, book_ids), len(component) > 1))
    return result
