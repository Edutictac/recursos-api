"""Comparació dels testimonis de servei que arriben en les capçaleres."""

from secrets import compare_digest


def same_token(supplied: str, expected: str) -> bool:
    """Compara en temps constant qualsevol text; sense testimoni configurat, res no val.

    `compare_digest` només admet `str` si és ASCII: es comparen els bytes perquè un
    testimoni amb altres caràcters siga incorrecte i no un error del servidor.
    """
    return bool(expected) and compare_digest(supplied.encode(), expected.encode())
