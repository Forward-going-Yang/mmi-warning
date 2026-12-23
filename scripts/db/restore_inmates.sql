BEGIN;
INSERT INTO public.inmate (inmate_id, inmate_no, name, gender, birth_date, crime, sentence_start, sentence_end, area_id, room, bed, risk_level, status, cell_id, created_at)
VALUES
('P-002','2024002','李某某','男','1991-09-02','故意伤害罪','2023-11-05','2028-11-04','A-01','07监室','02床','high','in_custody','C-M712e39bb', extract(epoch from now())::bigint*1000),
('P-003','2024003','王某某','男','1988-12-25','诈骗罪','2025-01-20','2028-01-19','A-02','03监室','01床','low','in_custody','C-03', extract(epoch from now())::bigint*1000),
('P-004','2024004','刘某某','男','1999-06-08','寻衅滋事罪','2024-08-01','2026-07-31','A-02','03监室','02床','medium','in_custody','C-03', extract(epoch from now())::bigint*1000),
('P-005','2024005','陈某某','男','1993-02-14','危险驾驶罪','2025-03-18','2026-09-17','A-03','01监室','01床','low','in_custody','C-01', extract(epoch from now())::bigint*1000),
('P-006','2024006','杨某某','男','1986-11-30','抢劫罪','2022-06-09','2030-06-08','A-03','01监室','02床','high','in_custody','C-01', extract(epoch from now())::bigint*1000)
ON CONFLICT (inmate_id) DO UPDATE SET deleted_at=NULL, name=EXCLUDED.name;
COMMIT;