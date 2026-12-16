-- Banco BICE · Nuevo Portal Empresas (login por portal con RUT y clave).
INSERT INTO banks (id, name, connector) VALUES ('bice', 'Banco BICE · Empresas', 'bice')
    ON CONFLICT (id) DO NOTHING;
