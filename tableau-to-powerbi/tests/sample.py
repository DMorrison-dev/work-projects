"""A small made-up workbook that uses the features the converter supports."""

WORKBOOK = """<?xml version='1.0' encoding='utf-8'?>
<workbook version='18.1'>
 <datasources>
  <datasource name='Parameters'>
   <column caption='Cutoff' datatype='date' name='[Parameter 1]' param-domain-type='any' value='#2026-01-15#'>
    <calculation class='tableau' formula='#2026-01-15#'/></column>
  </datasource>
  <datasource name='ds1' caption='Attendance'>
   <connection class='federated'><named-connections><named-connection name='x'>
     <connection class='textscan' filename='secret-server-path.csv'/></named-connection></named-connections>
    <metadata-records>
     <metadata-record class='column'><local-name>[student_id]</local-name><local-type>integer</local-type></metadata-record>
     <metadata-record class='column'><local-name>[student_name]</local-name><local-type>string</local-type></metadata-record>
     <metadata-record class='column'><local-name>[school]</local-name><local-type>string</local-type></metadata-record>
     <metadata-record class='column'><local-name>[level]</local-name><local-type>string</local-type></metadata-record>
     <metadata-record class='column'><local-name>[day]</local-name><local-type>date</local-type></metadata-record>
     <metadata-record class='column'><local-name>[absent]</local-name><local-type>integer</local-type></metadata-record>
    </metadata-records></connection>
   <column caption='Days Absent' datatype='integer' name='[c_lod]' role='measure' type='quantitative'>
    <calculation class='tableau' formula='{FIXED [student_id]: SUM([absent])}'/></column>
   <column caption='Before Cutoff' datatype='boolean' name='[c_cut]' role='dimension' type='nominal'>
    <calculation class='tableau' formula='[day] &lt;= [Parameters].[Parameter 1]'/></column>
   <column caption='Skip' datatype='string' name='[c_skip]' role='dimension' type='nominal'>
    <calculation class='tableau' formula='IF [student_id] = 48213 THEN &quot;skip&quot; ELSE &quot;keep&quot; END'/></column>
   <column caption='Level Group' datatype='string' name='[g_level]' role='dimension' type='nominal'>
    <calculation class='categorical-bin' column='[level]' new-bin='true'>
     <bin value='&quot;Proficient&quot;'><value>&quot;Level 3&quot;</value><value>&quot;Level 4&quot;</value></bin>
    </calculation></column>
  </datasource>
 </datasources>
 <worksheets>
  <worksheet name='Levels'>
   <layout-options><title><formatted-text><run>Levels at &lt;[ds1].[none:school:nk]&gt;</run></formatted-text></title></layout-options>
   <table><view>
     <datasource-dependencies datasource='ds1'>
      <column-instance column='[student_id]' derivation='CountD' name='[pcto:ctd:student_id:qk]' type='quantitative'>
       <table-calc ordering-type='Field' ordering-field='[ds1].[none:level:nk]' type='PctTotal'/></column-instance>
      <column-instance column='[level]' derivation='None' name='[none:level:nk]' type='nominal'/>
      <column-instance column='[school]' derivation='None' name='[none:school:nk]' type='nominal'/>
     </datasource-dependencies>
     <manual-sort column='[ds1].[none:level:nk]' direction='ASC'><dictionary>
      <bucket>"Level 4"</bucket><bucket>"Level 3"</bucket><bucket>"Level 1"</bucket></dictionary></manual-sort>
     <filter class='categorical' column='[ds1].[none:school:nk]'><groupfilter function='union'>
      <groupfilter function='member' level='[none:school:nk]' member='&quot;Maple School&quot;'/>
      <groupfilter function='member' level='[none:school:nk]' member='&quot;Oak School&quot;'/></groupfilter></filter>
    </view>
    <panes><pane><mark class='Bar'/><encodings><color column='[ds1].[none:level:nk]'/></encodings></pane></panes>
    <rows>[ds1].[none:school:nk]</rows><cols>[ds1].[pcto:ctd:student_id:qk]</cols></table>
  </worksheet>
  <worksheet name='Totals'>
   <table><view>
     <datasource-dependencies datasource='ds1'>
      <column-instance column='[c_lod]' derivation='Sum' name='[sum:c_lod:qk]' type='quantitative'/>
      <column-instance column='[day]' derivation='Month' name='[mn:day:ok]' type='ordinal'/>
      <column-instance column='[student_name]' derivation='None' name='[none:student_name:nk]' type='nominal'/>
      <column-instance column='[c_cut]' derivation='None' name='[none:c_cut:nk]' type='nominal'/>
     </datasource-dependencies>
     <filter class='categorical' column='[ds1].[none:student_name:nk]'>
      <groupfilter function='member' level='[none:student_name:nk]' member='&quot;Realperson, Zelda&quot;'/></filter>
     <filter class='categorical' column='[ds1].[none:c_cut:nk]'>
      <groupfilter function='member' level='[none:c_cut:nk]' member='true'/></filter>
    </view>
    <panes><pane><mark class='Automatic'/><encodings><text column='[ds1].[sum:c_lod:qk]'/></encodings></pane></panes>
    <rows>[ds1].[none:student_name:nk]</rows><cols>[ds1].[mn:day:ok]</cols></table>
  </worksheet>
  <worksheet name='Shape Map'>
   <table><view><datasource-dependencies datasource='ds1'>
      <column-instance column='[school]' derivation='None' name='[none:school:nk]' type='nominal'/>
     </datasource-dependencies></view>
    <panes><pane><mark class='Multipolygon'/><encodings><lod column='[ds1].[none:school:nk]'/></encodings></pane></panes>
    <rows/><cols/></table>
  </worksheet>
 </worksheets>
 <dashboards><dashboard name='Overview'><size maxheight='800' maxwidth='1000'/><zones>
   <zone h='100000' id='1' type-v2='layout-basic' w='100000' x='0' y='0'>
    <zone h='50000' id='2' name='Levels' w='60000' x='0' y='10000'/>
    <zone h='50000' id='3' name='Shape Map' w='40000' x='60000' y='10000'/>
    <zone h='8000' id='4' name='Levels' param='[ds1].[none:school:nk]' type-v2='filter' w='30000' x='0' y='0'/>
   </zone></zones></dashboard></dashboards>
</workbook>
"""
