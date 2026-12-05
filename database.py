import psycopg2
from psycopg2.extras import RealDictCursor

DB_CONFIG = {
    "host": "localhost",
    "port": 5432,
    "user": "postgres",
    "password": "1995",         # Cambia por tu contraseña local de Postgres
    "dbname": "alquiler_autos"  # Cambia por el nombre de tu base de datos
}

def get_connection():
    # RealDictCursor devuelve cada fila como un diccionario JSON-friendly
    return psycopg2.connect(**DB_CONFIG, cursor_factory=RealDictCursor)