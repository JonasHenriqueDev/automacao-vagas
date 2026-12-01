"""fila de pedidos de LLM para o Claude (rotina agendada)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-01 21:30:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('llm_fila',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('chave', sa.String(length=64), nullable=False),
    sa.Column('tarefa', sa.String(length=60), nullable=False),
    sa.Column('mensagens_json', sa.Text(), nullable=False),
    sa.Column('json_mode', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('max_tokens', sa.Integer(), nullable=True),
    sa.Column('vaga_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=20), server_default='pendente', nullable=False),
    sa.Column('resposta', sa.Text(), server_default='', nullable=False),
    sa.Column('modelo', sa.String(length=120), server_default='', nullable=False),
    sa.Column('erro', sa.Text(), server_default='', nullable=False),
    sa.Column('criado_em', sa.DateTime(), nullable=False),
    sa.Column('respondido_em', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('chave')
    )
    with op.batch_alter_table('llm_fila', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_llm_fila_tarefa'), ['tarefa'], unique=False)
        batch_op.create_index(batch_op.f('ix_llm_fila_status'), ['status'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('llm_fila', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_llm_fila_status'))
        batch_op.drop_index(batch_op.f('ix_llm_fila_tarefa'))
    op.drop_table('llm_fila')
