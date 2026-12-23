"""SQLAlchemy extension for fastbff.

Install with ``pip install 'fastbff[sqlalchemy]'``. The converter returns
raw row dictionaries or validates an explicit row type. Query execution
owns the final DTO validation and relation loading.
"""

from fastbff.integrations.sqlalchemy import SqlalchemyConverter
from fastbff.integrations.sqlalchemy import select_page

__all__ = ['SqlalchemyConverter', 'select_page']
