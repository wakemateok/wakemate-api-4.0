from .personalize_params import DEFAULTS


_FIELDS = ("m_c", "k_a", "k_c", "p0_value")


def load_params_by_user(cursor, supplied=None, only_user_id=None):
    """Use the same key for API UUID objects and psycopg2 UUID strings."""
    if supplied is not None:
        return {str(uid): {**DEFAULTS, **params} for uid, params in supplied.items()}

    query = "SELECT user_id, m_c, k_a, k_c, p0_value FROM users_params"
    if only_user_id is not None:
        query += " WHERE user_id = %s"
    cursor.execute(query, (only_user_id,) if only_user_id is not None else None)
    return {
        str(uid): {name: DEFAULTS[name] if value is None else float(value)
                   for name, value in zip(_FIELDS, values)}
        for uid, *values in cursor.fetchall()
    }
